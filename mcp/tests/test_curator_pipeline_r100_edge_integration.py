"""Integration proofs for standalone discrimination, supervisor reconciliation, CS-6 recovery, and step-up seams."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import unittest
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from agents_remember.application.curation_pipeline.lease import TerminationRequested
from agents_remember.application.role_launch_context import resolve_role_launch_context
from agents_remember.cli import paseo_status
from agents_remember.cli.paseo_catalog import (
    LauncherCatalog,
    LaunchSelectionRefused,
)
from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.pipeline.curate_execution import execute_pipeline_receipt
from agents_remember.cli.pipeline.curate_outcome import _commit_terminal_receipt
from agents_remember.cli.pipeline.delivery_handoff import (
    CandidateArtifacts,
    ResolvedRecipient,
    _interpret_delivery_answer,
    deliver_candidate_artifacts_to_reviewer,
)
from agents_remember.cli.pipeline.delivery_handoff import (
    classify_product_answer as _classify_product_answer,
)
from agents_remember.cli.pipeline.delivery_intents import drain_pipeline_delivery_intents
from agents_remember.cli.pipeline.delivery_ledger import (
    PURPOSE_CANDIDATE_HANDOFF,
    DeliveryIdentity,
    FailureIntentSpec,
    attach_candidate_handoff_intent,
    attach_terminal_failure_intents,
    deterministic_delivery_id,
)
from agents_remember.cli.pipeline.dispatch import (
    PipelineStartContext,
    start_pipeline_curator_execution,
)
from agents_remember.cli.pipeline.intake import (
    INTAKE_REVIEWER_CHECKED,
    INTAKE_STANDALONE_DASHBOARD,
)
from agents_remember.cli.pipeline.observer_journal import pipeline_journal_path
from agents_remember.cli.pipeline.options import (
    EffectiveCuratorDecision,
    request_targets_pipeline,
)
from agents_remember.cli.pipeline.recovery_index import (
    MAX_RECOVERY_INDEX_ENTRIES,
    _commit_tick_index_updates,
    _index_entry,
    _read_recovery_index,
    forget_pipeline_recovery_path,
    rebuild_pipeline_recovery_index,
    recover_pipeline_seats_tick,
    recovery_generation_key,
    recovery_index_path,
    register_pipeline_recovery_path,
)
from agents_remember.cli.pipeline.seat_store import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    PipelineSeatStore,
)
from agents_remember.cli.pipeline.worker_lifecycle import (
    PipelineTeardownOptions,
    teardown_pipeline_seat,
)
from agents_remember.cli.role_held_messages import sweep_held_messages
from agents_remember.cli.role_launch_receipts import (
    _archive_receipt,
    _receipt_path,
    _request_digest,
)
from agents_remember.cli.role_retirement_receipt import Retirement
from agents_remember.cli.role_start_execution import start_execution
from agents_remember.controlplane.held_store_layout import (
    HeldMessage,
    hold_message,
    note_held_receipt,
    record_lines,
)
from agents_remember.kernel._agentic_settings_core import CURATOR_PIPELINE_HARNESS
from agents_remember.models.host.port import AgentReading, MessageDelivery, SeatArchiveReply
from agents_remember.models.role_launcher import RoleDispatchRequest, RoleSelection
from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS
from curation_pipeline_repair_fixtures import (
    ScriptedBackend,
    build_leaf_world,
    make_repair_receipt_fixture,
    sample_checkpoint,
    write_repair_verdict_fixture,
)
from fastapi import HTTPException
from fastapi.responses import JSONResponse


@dataclass(frozen=True, slots=True)
class _World:
    config: Any
    task_ref: Any
    contract: Any
    task_dir: Path
    root: Path
    master_ref: dict[str, str]
    base_sel: dict[str, Any]


class _HostStub:
    def __init__(
        self,
        *,
        reachable: bool = True,
        send_entered: threading.Event | None = None,
        release_send: threading.Event | None = None,
    ) -> None:
        self.reachable = reachable
        self.send_entered = send_entered
        self.release_send = release_send
        self.sent: list[dict[str, Any]] = []
        self.stored: dict[str, set[str]] = {}
        self.lock = threading.Lock()

    def require_host(self, _config: Any) -> None:
        return None

    def read_seat(self, _config: Any, _agent_id: str) -> AgentReading:
        if not self.reachable:
            return AgentReading(
                reachable=False,
                found=False,
                archived=False,
                lifecycle="unknown",
                unreachable_reason="host down",
            )
        return AgentReading(
            reachable=True, found=True, archived=False, lifecycle="idle", last_turn="replied"
        )

    def send_message(self, _config: Any, payload: Any) -> MessageDelivery:
        if self.send_entered is not None:
            self.send_entered.set()
        if self.release_send is not None and not self.release_send.wait(timeout=HANG_GUARD_SECONDS):
            raise AssertionError("Timed out waiting for release_send signal")
        if not self.reachable:
            return MessageDelivery(readable=False, delivered=False, detail="host down")
        with self.lock:
            self.sent.append(
                {
                    "agentId": payload.agent_id,
                    "messageId": payload.message_id,
                    "text": payload.text,
                }
            )
            if payload.message_id:
                self.stored.setdefault(payload.agent_id, set()).add(payload.message_id)
        return MessageDelivery(readable=True, delivered=True, taken="started")

    def seat_has_message(self, _config: Any, agent_id: str, message_id: str) -> bool:
        return message_id in self.stored.get(agent_id, set())

    def seat_in_turn(self, _config: Any, _agent_id: str) -> bool:
        return False

    def owns_execution(self, reference: Any) -> bool:
        return (
            isinstance(reference, dict) and reference.get("kind") != GUIDED_PIPELINE_EXECUTION_KIND
        )

    def unoffered_role_providers(self) -> tuple[str, ...]:
        return ()

    def turn_ended_agents(self, _config: Any, _seen: dict[str, str]) -> list[str]:
        return []

    def archive_seat(self, config: Any, agent_id: str) -> SeatArchiveReply:
        del config
        return SeatArchiveReply(
            agent_id=agent_id,
            found=True,
            archived=True,
            already_archived=False,
            reason="",
            text="ok",
        )

    def status_row(
        self, reading: AgentReading, previous_status: str, resume_refusal: str | None = None
    ) -> Any:
        return paseo_status.status_row(reading, previous_status, resume_refusal)


def _patch_host(host: _HostStub) -> Any:
    @contextlib.contextmanager
    def _ctx() -> Any:
        with (
            patch("agents_remember.cli.paseo_role_caller.host_port", return_value=host),
            patch("agents_remember.cli.paseo_role_tools.host_port", return_value=host),
            patch("agents_remember.cli.role_launch_liveness.host_port", return_value=host),
            patch("agents_remember.cli.role_launch_receipts.host_port", return_value=host),
            patch("agents_remember.cli.role_launch_routes.host_port", return_value=host),
            patch("agents_remember.cli.role_message_delivery.host_port", return_value=host),
            patch("agents_remember.cli.role_held_messages.host_port", return_value=host),
            patch("agents_remember.cli.pipeline.delivery_intents.host_port", return_value=host),
        ):
            yield

    return _ctx()


def _make_world(root: Path) -> _World:
    config, task_ref, contract, task_dir = build_leaf_world(root)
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
    master_ref = {"repository": "demo-repo", "path": "261210_demo/task.json"}
    base_sel = {
        "masterDocumentRef": master_ref,
        "taskDocumentRef": task_ref.model_dump(mode="json"),
    }
    return _World(config, task_ref, contract, task_dir, root, master_ref, base_sel)


def _write_seat(
    world: _World, role: str, selection: dict[str, Any], agent_id: str
) -> tuple[Path, dict[str, Any]]:
    path = _receipt_path(world.config, RoleSelection.model_validate({**selection, "role": role}))
    ws = world.root / f"ws-{role}-{agent_id[:8]}"
    ws.mkdir(parents=True, exist_ok=True)
    rec: dict[str, Any] = {
        "schema": "ar-role-execution/v1",
        "requestId": str(uuid.uuid4()),
        "role": role,
        "selection": {**selection, "role": role},
        "agentId": agent_id,
        "status": "completed",
        "hostAgentExists": True,
        "heldStoreGeneration": 0,
        "execution": {"agentId": agent_id},
        "workspace": {"path": ws.as_posix()},
        "createdAt": "2026-12-16T20:00:00Z",
        "updatedAt": "2026-12-16T20:00:00Z",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    return path, rec


def _write_pipeline_receipt(
    world: _World,
    *,
    path: Path | None = None,
    status: str = "failed",
    intake_mode: str = INTAKE_REVIEWER_CHECKED,
    repair_round: int = 1,
) -> tuple[Path, dict[str, Any]]:
    rpath = path or _receipt_path(
        world.config, RoleSelection.model_validate({**world.base_sel, "role": "curator"})
    )
    rec: dict[str, Any] = {
        "schema": "ar-role-execution/v1",
        "requestId": str(uuid.uuid4()),
        "role": "curator",
        "selection": {**world.base_sel, "role": "curator"},
        "agentId": str(uuid.uuid4()),
        "parentAgentId": None if intake_mode == INTAKE_STANDALONE_DASHBOARD else "stale-parent",
        "status": status,
        "startingAt": (datetime.now(UTC) - timedelta(seconds=240))
        .isoformat()
        .replace("+00:00", "Z"),
        "heldStoreGeneration": 0,
        "repairRound": repair_round,
        "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
        "hostAgentExists": False,
        "pipelineProfile": "local-strata",
        "intakeMode": intake_mode,
        "runnerStderrLog": (world.root / "stderr.log").as_posix(),
        "pipelineLaunchSpec": {
            "configPath": world.config.config_path.as_posix(),
            "contractPath": world.contract.contract_path.as_posix(),
            "coordinationRoot": world.config.coordination_root.as_posix(),
            "leafId": "261210-DM-L1",
            "profileName": "local-strata",
            "profileModel": "qwen3-32b",
            "reportPath": (world.root / "report.md").as_posix(),
        },
        "report": {
            "path": (world.root / "report.md").as_posix(),
            "canonicalPath": (world.root / "report.md").as_posix(),
        },
        "workspace": {
            "path": world.contract.worktree_group.as_posix(),
            "memoryRoot": world.contract.memory_worktree.as_posix(),
        },
    }
    rpath.parent.mkdir(parents=True, exist_ok=True)
    rpath.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    return rpath, rec


def _write_settings(root: Path, payload: dict[str, Any]) -> dict[str, str]:
    xdg = root / "xdg"
    path = xdg / "agents-remember" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return {"XDG_CONFIG_HOME": xdg.as_posix()}


def _base_settings(
    *, step_up: dict[str, Any] | None = None, leaf_curator: dict[str, Any] | None = None
) -> dict[str, Any]:
    curator: dict[str, Any] = {"harness": CURATOR_PIPELINE_HARNESS, "model": "local-strata"}
    if step_up is not None:
        curator["stepUp"] = step_up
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
        "roles": {"curator": curator},
    }
    if leaf_curator is not None:
        orch["rolesPerLevel"] = {"leaf": {"curator": leaf_curator}}
    return {"orchestration": orch}


def _assert_f1_f2_f3_standalone_authority_and_sweep(tc: unittest.TestCase, world: _World) -> None:
    mgr_id, rev_id = str(uuid.uuid4()), str(uuid.uuid4())
    _write_seat(world, "manager", {"masterDocumentRef": world.master_ref}, mgr_id)
    host = _HostStub()

    _rpath, standalone = _write_pipeline_receipt(
        world, intake_mode=INTAKE_STANDALONE_DASHBOARD, repair_round=1
    )
    attach_terminal_failure_intents(standalone, FailureIntentSpec(stop_reason="gate_failed"))
    tc.assertEqual(standalone["pipelineDeliveries"], [])
    tc.assertEqual(standalone["pipelineOutcome"]["deliveryState"], "not-applicable")
    tc.assertIsNone(standalone.get("pendingDelivery"))
    ans = deliver_candidate_artifacts_to_reviewer(
        world.config,
        standalone,
        CandidateArtifacts("a" * 40, "b" * 40, (world.root / "r.md").as_posix()),
    )
    tc.assertEqual(ans["deliveryState"], "not-applicable")
    tc.assertEqual(host.sent, [])

    _write_seat(world, "reviewer", world.base_sel, rev_id)
    ckpt_path, code_tree, mem_tree = sample_checkpoint(world.contract, world.root / "round-1")
    verdict_json, verdict_sha = write_repair_verdict_fixture(
        world.root, ckpt_path, code_tree, mem_tree, world.task_dir
    )
    rec_path, _rep, base_rec, _stub = make_repair_receipt_fixture(
        world.root,
        (world.config, world.task_ref, world.contract),
        (verdict_json, verdict_sha),
        mem_tree,
    )
    base_rec["selection"] = {**world.base_sel, "role": "curator"}
    base_rec["pipelineLaunchSpec"]["coordinationRoot"] = (world.root / "wrong-coord").as_posix()
    rec_path.write_text(json.dumps(base_rec), encoding="utf-8")
    with _patch_host(host):
        tc.assertEqual(execute_pipeline_receipt(rec_path, repair_verdict_path=verdict_json), 1)
    tc.assertEqual(host.sent, [])
    after_child = json.loads(rec_path.read_text(encoding="utf-8"))
    tc.assertEqual(after_child["stopReason"], "authority_mismatch")
    tc.assertTrue(after_child.get("supervisorReconcilePending"))
    register_pipeline_recovery_path(world.config.coordination_root, rec_path, after_child)
    with _patch_host(host):
        tc.assertGreaterEqual(recover_pipeline_seats_tick(world.config), 1)
    tc.assertEqual({m["agentId"] for m in host.sent}, {mgr_id, rev_id})
    after_sup = json.loads(rec_path.read_text(encoding="utf-8"))
    tc.assertFalse(after_sup.get("supervisorReconcilePending"))

    host.sent.clear()
    rpath_f3, rec_f3 = _write_pipeline_receipt(world, status="failed")
    rec_f3["stopReason"] = "spawn_failed"
    attach_terminal_failure_intents(rec_f3, FailureIntentSpec(stop_reason="spawn_failed"))
    rpath_f3.write_text(json.dumps(rec_f3, indent=2), encoding="utf-8")
    hold_message(
        rec_f3["workspace"]["path"],
        rec_f3["agentId"],
        HeldMessage(
            sender_line="From reviewer",
            sender_agent_id=rev_id,
            text="code PASS",
            reason="start-unfinished",
        ),
    )
    note_held_receipt(world.config, rpath_f3)
    with _patch_host(host):
        sweep_held_messages(world.config)
    post_sweep = json.loads(rpath_f3.read_text(encoding="utf-8"))
    tc.assertEqual(post_sweep["status"], "failed")
    tc.assertEqual(post_sweep["stopReason"], "spawn_failed")
    with _patch_host(host):
        drain_pipeline_delivery_intents(world.config, rpath_f3)
    tc.assertEqual({m["agentId"] for m in host.sent}, {mgr_id, rev_id})


def _assert_f4_tick_reclamation(
    tc: unittest.TestCase, world: _World, host: _HostStub, idx_path: Path
) -> None:
    for count in (2, 5):
        idx_path.unlink(missing_ok=True)
        for j in range(count):
            rp = world.root / f"reclaim-{count}" / f"seat-{j}.json"
            _, rrec = _write_pipeline_receipt(world, path=rp, status="failed")
            attach_terminal_failure_intents(rrec, FailureIntentSpec(stop_reason="gate_failed"))
            rp.write_text(json.dumps(rrec, indent=2), encoding="utf-8")
            register_pipeline_recovery_path(world.config.coordination_root, rp, rrec)
        tc.assertEqual(len(json.loads(idx_path.read_text(encoding="utf-8"))["entries"]), count)
        with _patch_host(host):
            ticks = 0
            while recover_pipeline_seats_tick(world.config, max_entries=2) > 0:
                ticks += 1
                tc.assertLessEqual(ticks, count + 2)
        tc.assertGreaterEqual(ticks, (count + 1) // 2)
        tc.assertEqual(json.loads(idx_path.read_text(encoding="utf-8"))["entries"], {})


def _assert_f4_cs6_cap_rotation_quiescence_and_reclamation(
    tc: unittest.TestCase, world: _World
) -> None:
    mgr_id = str(uuid.uuid4())
    _write_seat(world, "manager", {"masterDocumentRef": world.master_ref}, mgr_id)
    idx_path = recovery_index_path(world.config.coordination_root)
    idx_path.unlink(missing_ok=True)

    for i in range(MAX_RECOVERY_INDEX_ENTRIES + 4):
        cap_path, cap_rec = _write_pipeline_receipt(
            world, path=world.root / f"cap-{i:03d}.json", status="running"
        )
        register_pipeline_recovery_path(world.config.coordination_root, cap_path, cap_rec)
    idx_data = json.loads(idx_path.read_text(encoding="utf-8"))
    tc.assertEqual(len(idx_data["entries"]), MAX_RECOVERY_INDEX_ENTRIES)
    for k in list(idx_data["entries"]):
        forget_pipeline_recovery_path(world.config.coordination_root, Path(k))
    tc.assertEqual(json.loads(idx_path.read_text(encoding="utf-8"))["entries"], {})

    host = _HostStub()
    tail_paths: list[Path] = []
    for i in range(18):
        p = world.root / "rot" / f"seat-{i:02d}.json"
        if i < 16:
            _, rec = _write_pipeline_receipt(world, path=p, status="running")
            rec["pipelineProcess"] = {"pid": os.getpid(), "startTicks": 1, "bootId": "live"}
        else:
            _, rec = _write_pipeline_receipt(world, path=p, status="failed")
            attach_terminal_failure_intents(rec, FailureIntentSpec(stop_reason="gate_failed"))
            tail_paths.append(p)
        p.write_text(json.dumps(rec, indent=2), encoding="utf-8")
        register_pipeline_recovery_path(world.config.coordination_root, p, rec)
    with (
        patch(
            "agents_remember.cli.pipeline.worker_lifecycle.check_process_liveness",
            return_value="alive",
        ),
        _patch_host(host),
    ):
        tc.assertEqual(recover_pipeline_seats_tick(world.config, max_entries=16), 16)
        tc.assertEqual(recover_pipeline_seats_tick(world.config, max_entries=16), 16)
    tc.assertEqual(len([m for m in host.sent if m["agentId"] == mgr_id]), 2)
    idx_after_rot = json.loads(idx_path.read_text(encoding="utf-8"))["entries"]
    for p in tail_paths:
        tc.assertEqual(
            json.loads(p.read_text(encoding="utf-8"))["pipelineOutcome"]["deliveryState"],
            "delivered",
        )
        tc.assertNotIn(str(p.resolve()), idx_after_rot)

    _assert_f4_tick_reclamation(tc, world, host, idx_path)

    idx_path.unlink(missing_ok=True)
    down_host = _HostStub(reachable=False)
    qp, qrec = _write_pipeline_receipt(world, path=world.root / "q.json", status="failed")
    attach_terminal_failure_intents(qrec, FailureIntentSpec(stop_reason="gate_failed"))
    qp.write_text(json.dumps(qrec, indent=2), encoding="utf-8")
    register_pipeline_recovery_path(world.config.coordination_root, qp, qrec)
    with _patch_host(down_host):
        tc.assertEqual(recover_pipeline_seats_tick(world.config), 1)
        mtime_r1 = qp.stat().st_mtime_ns
        mtime_i1 = idx_path.stat().st_mtime_ns
        for _ in range(2):
            tc.assertEqual(recover_pipeline_seats_tick(world.config), 0)
            tc.assertEqual(qp.stat().st_mtime_ns, mtime_r1)
            tc.assertEqual(idx_path.stat().st_mtime_ns, mtime_i1)
    tc.assertEqual(list(world.config.coordination_root.rglob("*.undelivered.md")), [])


def _assert_f6_terminal_lines_and_f7_semantics(
    tc: unittest.TestCase, world: _World, rev_path: Path, rev_rec: dict[str, Any], host: _HostStub
) -> None:
    rev_id = str(rev_rec["agentId"])
    rp_ok, rec_ok = _write_pipeline_receipt(
        world, path=world.root / "f6-ok.json", status="completed"
    )
    attach_candidate_handoff_intent(
        rec_ok, code_tree="a" * 40, memory_tree="b" * 40, report_path="r.md"
    )
    did_ok = deterministic_delivery_id(
        DeliveryIdentity(
            rec_ok["agentId"], rec_ok["requestId"], 1, PURPOSE_CANDIDATE_HANDOFF, "reviewer", rev_id
        )
    )
    rec_ok["pipelineDeliveries"][0].update(
        state="uncertain", deliveryId=did_ok, recipientAgentId=rev_id
    )
    rp_ok.write_text(json.dumps(rec_ok, indent=2), encoding="utf-8")
    record_lines(
        rev_rec,
        [{"id": did_ok, "senderAgentId": rec_ok["agentId"], "senderLine": "From curator"}],
        "delivered",
    )
    rev_path.write_text(json.dumps(rev_rec, indent=2), encoding="utf-8")
    with _patch_host(host):
        drain_pipeline_delivery_intents(world.config, rp_ok)
    done_ok = json.loads(rp_ok.read_text(encoding="utf-8"))
    tc.assertTrue(done_ok["pipelineOutcome"]["handoffDelivered"])
    tc.assertEqual(done_ok["pipelineOutcome"]["deliveryState"], "delivered")

    rp_wd, rec_wd = _write_pipeline_receipt(
        world, path=world.root / "f6-wd.json", status="completed"
    )
    attach_candidate_handoff_intent(
        rec_wd, code_tree="a" * 40, memory_tree="b" * 40, report_path="r.md"
    )
    did_wd = deterministic_delivery_id(
        DeliveryIdentity(
            rec_wd["agentId"], rec_wd["requestId"], 1, PURPOSE_CANDIDATE_HANDOFF, "reviewer", rev_id
        )
    )
    rec_wd["pipelineDeliveries"][0].update(
        state="uncertain", deliveryId=did_wd, recipientAgentId=rev_id
    )
    rp_wd.write_text(json.dumps(rec_wd, indent=2), encoding="utf-8")
    record_lines(
        rev_rec,
        [{"id": did_wd, "senderAgentId": rec_wd["agentId"], "senderLine": "From curator"}],
        "withdrawn",
    )
    rev_path.write_text(json.dumps(rev_rec, indent=2), encoding="utf-8")
    with _patch_host(host):
        drain_pipeline_delivery_intents(world.config, rp_wd)
    done_wd = json.loads(rp_wd.read_text(encoding="utf-8"))
    tc.assertFalse(done_wd["pipelineOutcome"]["handoffDelivered"])
    tc.assertEqual(done_wd["pipelineDeliveries"][0]["state"], "pending")

    tc.assertEqual(
        _classify_product_answer(
            {"status": "held", "heldReason": "permission-pending", "heldMessageId": "h1"},
            recipient_role="manager",
        )[0],
        "permission-pending",
    )
    tc.assertEqual(
        _interpret_delivery_answer(
            world.config,
            rec_ok,
            rev_id,
            {"status": "held", "heldReason": "permission-pending", "heldMessageId": "h2"},
            CandidateArtifacts("a" * 40, "b" * 40, "r.md"),
        )["deliveryState"],
        "permission-pending",
    )


def _assert_f7_race_and_f8_termination(
    tc: unittest.TestCase, world: _World, ids: tuple[str, str], host: _HostStub
) -> None:
    mgr_id, rev_id = ids
    entered, release = threading.Event(), threading.Event()
    race_host = _HostStub(send_entered=entered, release_send=release)
    rp_race, rec_race = _write_pipeline_receipt(
        world, path=world.root / "race.json", status="failed"
    )
    rec_race["intakeMode"] = "direct"
    attach_terminal_failure_intents(rec_race, FailureIntentSpec(stop_reason="gate_failed"))
    rp_race.write_text(json.dumps(rec_race, indent=2), encoding="utf-8")
    with _patch_host(race_host):
        t1 = threading.Thread(target=drain_pipeline_delivery_intents, args=(world.config, rp_race))
        t1.start()
        tc.assertTrue(entered.wait(timeout=HANG_GUARD_SECONDS))
        try:
            competing = drain_pipeline_delivery_intents(world.config, rp_race)
        finally:
            release.set()
        t1.join(timeout=HANG_GUARD_SECONDS)
        tc.assertFalse(t1.is_alive())
    tc.assertEqual(len(race_host.sent), 1)
    tc.assertIsNotNone(competing)

    rp_exc, rec_exc = _write_pipeline_receipt(
        world, path=world.root / "exc.json", status="completed"
    )
    attach_candidate_handoff_intent(
        rec_exc, code_tree="a" * 40, memory_tree="b" * 40, report_path="r.md"
    )
    rp_exc.write_text(json.dumps(rec_exc, indent=2), encoding="utf-8")
    with (
        patch(
            "agents_remember.cli.paseo_role_tools.send_role_message",
            side_effect=RuntimeError("reset"),
        ),
        _patch_host(host),
    ):
        drain_pipeline_delivery_intents(world.config, rp_exc)
    after_exc = json.loads(rp_exc.read_text(encoding="utf-8"))
    tc.assertEqual(after_exc["pipelineDeliveries"][0]["state"], "uncertain")
    tc.assertIsNotNone(after_exc["pipelineDeliveries"][0]["deliveryId"])

    host.sent.clear()
    (world.root / "f8v").mkdir(parents=True, exist_ok=True)
    ckpt_path, code_tree, mem_tree = sample_checkpoint(world.contract, world.root / "r1-f8")
    verdict_json, verdict_sha = write_repair_verdict_fixture(
        world.root / "f8v", ckpt_path, code_tree, mem_tree, world.task_dir
    )
    rec_p8, _rep8, base_r8, stub8 = make_repair_receipt_fixture(
        world.root,
        (world.config, world.task_ref, world.contract),
        (verdict_json, verdict_sha),
        mem_tree,
    )
    base_r8["selection"] = {**world.base_sel, "role": "curator"}
    rec_p8.write_text(json.dumps(base_r8), encoding="utf-8")
    with (
        patch(
            "agents_remember.cli.pipeline.curate_execution.load_agentic_settings",
            return_value=stub8,
        ),
        patch(
            "agents_remember.cli.pipeline.curate_execution.build_backend",
            return_value=ScriptedBackend([]),
        ),
        patch(
            "agents_remember.cli.pipeline.curate_execution.run_scoped_review_repair",
            side_effect=TerminationRequested("SIGTERM"),
        ),
        _patch_host(host),
    ):
        tc.assertEqual(execute_pipeline_receipt(rec_p8, repair_verdict_path=verdict_json), 1)
    tc.assertEqual(json.loads(rec_p8.read_text(encoding="utf-8"))["stopReason"], "terminated")
    tc.assertEqual({m["agentId"] for m in host.sent}, {mgr_id, rev_id})


def _assert_p1_remaining_gaps(
    tc: unittest.TestCase, world: _World, mgr_path: Path, ids: tuple[str, str], host: _HostStub
) -> None:
    mgr_id, rev_id = ids
    host.sent.clear()
    (world.root / "report.md").write_text("# Curator report\n", encoding="utf-8")
    rp_pre, rec_pre = _write_pipeline_receipt(world, status="completed")
    attach_candidate_handoff_intent(
        rec_pre,
        code_tree="a" * 40,
        memory_tree="b" * 40,
        report_path=(world.root / "report.md").as_posix(),
    )
    rp_pre.write_text(json.dumps(rec_pre, indent=2), encoding="utf-8")
    register_pipeline_recovery_path(world.config.coordination_root, rp_pre, rec_pre)
    with _patch_host(host):
        recover_pipeline_seats_tick(world.config)
    saved_pre = json.loads(rp_pre.read_text(encoding="utf-8"))
    tc.assertTrue(
        saved_pre["pipelineOutcome"]["handoffDelivered"],
        msg=f"handoff not delivered: {saved_pre.get('pipelineDeliveries')}",
    )
    stale_r1 = {**rec_pre, "repairRound": 1}
    rec_pre["repairRound"] = 2
    rp_pre.write_text(json.dumps(rec_pre, indent=2), encoding="utf-8")
    tc.assertIsNone(
        _commit_terminal_receipt(
            rp_pre,
            stale_r1,
            {"status": "completed", "stopReason": "completed", "detail": "late"},
            world.root / "r.md",
        )
    )

    host.sent.clear()
    mgr_path.write_text("{bad", encoding="utf-8")
    rp_split, rec_split = _write_pipeline_receipt(
        world, path=world.root / "split.json", status="failed"
    )
    attach_terminal_failure_intents(rec_split, FailureIntentSpec(stop_reason="gate_failed"))
    rp_split.write_text(json.dumps(rec_split, indent=2), encoding="utf-8")
    with _patch_host(host):
        drain_pipeline_delivery_intents(world.config, rp_split)
    tc.assertEqual([m["agentId"] for m in host.sent], [rev_id])
    split_saved = json.loads(rp_split.read_text(encoding="utf-8"))
    by_role = {i["recipientRole"]: i["state"] for i in split_saved["pipelineDeliveries"]}
    tc.assertEqual(by_role, {"manager": "pending", "reviewer": "accepted"})
    _write_seat(world, "manager", {"masterDocumentRef": world.master_ref}, mgr_id)

    host.sent.clear()
    rp_ab, rec_ab = _write_pipeline_receipt(world, path=world.root / "ab.json", status="starting")
    rec_ab["intakeMode"] = "direct"
    rp_ab.write_text(json.dumps(rec_ab, indent=2), encoding="utf-8")
    register_pipeline_recovery_path(world.config.coordination_root, rp_ab, rec_ab)
    with _patch_host(host):
        recover_pipeline_seats_tick(world.config)
    tc.assertEqual(json.loads(rp_ab.read_text(encoding="utf-8"))["stopReason"], "spawn_abandoned")
    tc.assertEqual([m["agentId"] for m in host.sent], [mgr_id])

    host.sent.clear()
    rp_h, rec_h = _write_pipeline_receipt(world, path=world.root / "held.json", status="failed")
    attach_terminal_failure_intents(rec_h, FailureIntentSpec(stop_reason="gate_failed"))
    for it in rec_h["pipelineDeliveries"]:
        it["state"] = "permission-pending" if it["recipientRole"] == "manager" else "held"
    rp_h.write_text(json.dumps(rec_h, indent=2), encoding="utf-8")
    with _patch_host(host):
        drain_pipeline_delivery_intents(world.config, rp_h)
    tc.assertEqual(host.sent, [])


def _assert_f5_replay_and_f9_warnings(
    tc: unittest.TestCase, world: _World, sel: dict[str, Any], env: dict[str, str]
) -> None:
    from agents_remember.cli.role_launch_admission import (  # noqa: PLC0415
        Admission,
        prepare_first_run_for,
    )

    hosted_id = str(uuid.uuid4())
    hosted_path, hosted_rec = _write_seat(world, "curator", world.base_sel, hosted_id)
    req_replay = RoleDispatchRequest.model_validate(
        {**sel, "requestId": hosted_rec["requestId"], "action": "start", "stepUp": "Old step-up"}
    )
    ctx_replay = resolve_role_launch_context(world.config, req_replay)
    hosted_rec["requestDigest"] = _request_digest(ctx_replay, req_replay)
    hosted_rec["parentAgentId"] = "mgr-1"
    hosted_path.write_text(json.dumps(hosted_rec, indent=2), encoding="utf-8")
    none_env = _write_settings(world.root / "none-p2", _base_settings(step_up=None))
    with (
        patch.dict(os.environ, none_env),
        patch("agents_remember.cli.role_launch_routes._require_paseo_runtime") as req_paseo,
        _patch_host(_HostStub()),
    ):
        prepare_first_run_for(world.config, req_replay, Admission(hosted_path, existing=True))
        replay_resp = start_execution(
            world.config, req_replay, StartingAgent("mgr-1", "manager", "261210-DM")
        )
    req_paseo.assert_called_once()
    tc.assertEqual(replay_resp.status_code, 200)
    replay_body = json.loads(bytes(replay_resp.body))
    tc.assertEqual(replay_body["requestId"], hosted_rec["requestId"])
    tc.assertEqual(replay_body["execution"]["agentId"], hosted_id)
    hosted_path.unlink()

    with patch.dict(os.environ, env):
        req_ov = RoleDispatchRequest.model_validate(
            {
                **sel,
                "requestId": str(uuid.uuid4()),
                "action": "start",
                "stepUp": "Escalate",
                "agentOverride": {"agentId": CURATOR_PIPELINE_HARNESS, "modelId": "local-strata"},
            }
        )
        with patch(
            "agents_remember.application.role_launch_context.resolve_role_launch_context",
            side_effect=RuntimeError("unreadable"),
        ):
            tc.assertTrue(request_targets_pipeline(world.config, req_ov))
        req_warn = RoleDispatchRequest.model_validate(
            {**sel, "requestId": str(uuid.uuid4()), "action": "start"}
        )
        ctx_w = resolve_role_launch_context(world.config, req_warn)
        warn_path = _receipt_path(world.config, RoleSelection.model_validate(sel))
        warn_path.unlink(missing_ok=True)
        with patch(
            "agents_remember.cli.pipeline.dispatch._prepare_pipeline_start_inputs",
            return_value=(world.contract, None, None),
        ):
            resp = start_pipeline_curator_execution(
                world.config,
                ctx_w,
                req_warn,
                PipelineStartContext(
                    StartingAgent("mgr-1", "manager", "261210-DM"), True, warn_path, "dig"
                ),
                decision=EffectiveCuratorDecision(
                    selected_defaults={
                        "agent": CURATOR_PIPELINE_HARNESS,
                        "stepUpWarning": "Unreadable review state; stayed on base.",
                    },
                    effective_agent=CURATOR_PIPELINE_HARNESS,
                    targets_pipeline=True,
                ),
            )
        tc.assertIsNotNone(resp)
        tc.assertEqual(
            json.loads(warn_path.read_text(encoding="utf-8")).get("warning"),
            "Unreadable review state; stayed on base.",
        )
        warn_path.unlink(missing_ok=True)


def _assert_seam1_and_level_precedence(
    tc: unittest.TestCase, world: _World, sel: dict[str, Any], env: dict[str, str]
) -> None:
    with patch.dict(os.environ, env):
        req_step = RoleDispatchRequest.model_validate(
            {**sel, "requestId": str(uuid.uuid4()), "action": "start", "stepUp": "Escalate seam 1"}
        )
        hosted_calls: list[str] = []
        pipe_calls: list[str] = []

        def _fake_prep(_cfg: Any, _req: Any, **_kw: Any) -> dict[str, Any]:
            hosted_calls.append("hosted")
            raise RuntimeError("hosted-reached")

        def _fake_pipe(*_a: Any, **_kw: Any) -> JSONResponse:
            pipe_calls.append("pipeline")
            return JSONResponse({"ok": True, "pipeline": True})

        starter = StartingAgent("mgr-1", "manager", "261210-DM")
        with (
            _patch_host(_HostStub()),
            patch(
                "agents_remember.cli.role_start_execution.prepare_role_handover",
                side_effect=_fake_prep,
            ),
            patch(
                "agents_remember.cli.pipeline.dispatch.start_pipeline_curator_execution",
                side_effect=_fake_pipe,
            ),
            tc.assertRaisesRegex(RuntimeError, "hosted-reached"),
        ):
            start_execution(world.config, req_step, starter)
        tc.assertEqual((hosted_calls, pipe_calls), (["hosted"], []))

        req_base = RoleDispatchRequest.model_validate(
            {**sel, "requestId": str(uuid.uuid4()), "action": "start"}
        )
        with patch(
            "agents_remember.cli.pipeline.dispatch.start_pipeline_curator_execution",
            side_effect=_fake_pipe,
        ):
            ans = start_execution(world.config, req_base, starter)
        tc.assertEqual(ans.status_code, 200)
        tc.assertEqual(pipe_calls, ["pipeline"])

        pred_path, _ = _write_pipeline_receipt(world, status="failed")
        before_bytes = pred_path.read_bytes()
        pipe_calls.clear()
        empty_cat = LauncherCatalog(origin="fresh", agents=(), model_options="metadata")
        with (
            _patch_host(_HostStub()),
            patch(
                "agents_remember.cli.role_launch_preparation.launcher_catalog",
                return_value=empty_cat,
            ),
            patch(
                "agents_remember.cli.pipeline.dispatch.start_pipeline_curator_execution",
                side_effect=_fake_pipe,
            ),
            tc.assertRaises((HTTPException, LaunchSelectionRefused)),
        ):
            start_execution(world.config, req_step, starter)
        tc.assertEqual(pipe_calls, [])
        tc.assertEqual(pred_path.read_bytes(), before_bytes)
        tc.assertEqual(json.loads(pred_path.read_text(encoding="utf-8"))["status"], "failed")

    lvl_env = _write_settings(
        world.root / "lvl", _base_settings(leaf_curator={"harness": "codex", "model": "gpt-5"})
    )
    with patch.dict(os.environ, lvl_env):
        req_lvl = RoleDispatchRequest.model_validate(
            {**sel, "requestId": str(uuid.uuid4()), "action": "start"}
        )
        tc.assertFalse(request_targets_pipeline(world.config, req_lvl))


def _assert_cas_recovery_and_teardown_lifecycle_proofs(
    tc: unittest.TestCase, world: _World
) -> None:
    idx_path = recovery_index_path(world.config.coordination_root)
    idx_path.unlink(missing_ok=True)
    cas_path, rec_r1 = _write_pipeline_receipt(
        world, path=world.root / "cas-seat.json", status="running", repair_round=1
    )
    g1 = recovery_generation_key(rec_r1)
    rec_r2 = {**rec_r1, "repairRound": 2}
    g2 = recovery_generation_key(rec_r2)
    register_pipeline_recovery_path(world.config.coordination_root, cas_path, rec_r1)
    cas_path.write_text(json.dumps(rec_r2, indent=2), encoding="utf-8")
    register_pipeline_recovery_path(world.config.coordination_root, cas_path, rec_r2)
    tc.assertFalse(
        register_pipeline_recovery_path(world.config.coordination_root, cas_path, rec_r1)
    )
    tc.assertFalse(
        forget_pipeline_recovery_path(
            world.config.coordination_root, cas_path, expected_generation=g1
        )
    )
    stale_meta = _index_entry(
        cas_path.resolve().as_posix(),
        {**rec_r1, "status": "completed"},
        last_checked_at="2026-12-20T00:00:00Z",
    )
    _commit_tick_index_updates(idx_path, {cas_path.resolve().as_posix(): (g1, stale_meta)})
    on_disk = json.loads(idx_path.read_text(encoding="utf-8"))["entries"][
        cas_path.resolve().as_posix()
    ]
    tc.assertEqual((on_disk["repairRound"], on_disk["status"]), (2, "running"))
    tc.assertTrue(
        forget_pipeline_recovery_path(
            world.config.coordination_root, cas_path, expected_generation=g2
        )
    )

    # pending-conflict halts retire/replace before signaling worker or archiving inner/outer seats.
    td_path, td_rec = _write_pipeline_receipt(
        world, path=world.root / "td-conflict.json", status="running"
    )
    td_rec["pipelineProcess"] = {"pid": os.getpid(), "startTicks": 1, "bootId": "b1"}
    td_rec["retireIntent"] = {
        "caller": "manager",
        "callerAgentId": "mgr-other",
        "reason": "existing retire",
        "detail": "Existing retirement in flight.",
        "replacementRequestId": "req-other",
        "at": "2026-12-20T00:00:00Z",
    }
    td_path.write_text(json.dumps(td_rec, indent=2), encoding="utf-8")
    host = _HostStub()
    for reason in ("retire", "replace"):
        with (
            patch(
                "agents_remember.cli.pipeline.worker_lifecycle.stop_pipeline_process"
            ) as stop_mock,
            patch(
                "agents_remember.cli.pipeline.worker_lifecycle.settle_pipeline_inner_seats"
            ) as inner_mock,
            patch(
                "agents_remember.cli.pipeline.worker_lifecycle.settle_outer_observer_seat"
            ) as outer_mock,
        ):
            res = teardown_pipeline_seat(
                world.config,
                td_path,
                td_rec,
                PipelineTeardownOptions(
                    reason=reason,  # type: ignore[arg-type]
                    interrupt_turn=True,
                    host=host,
                    intent=Retirement(
                        caller="architect",
                        caller_agent_id="arch-1",
                        reason="competing",
                        detail="Competing retirement.",
                        replacement_request_id="req-mine" if reason == "replace" else None,
                    ),
                ),
            )
        tc.assertEqual((res.ok, res.status), (False, "pending-conflict"))
        stop_mock.assert_not_called()
        inner_mock.assert_not_called()
        outer_mock.assert_not_called()

    # Concurrent live process without interrupt_turn clears retireIntent so no hold stays stranded.
    td_rec.pop("retireIntent", None)
    td_path.write_text(json.dumps(td_rec, indent=2), encoding="utf-8")
    with patch(
        "agents_remember.cli.pipeline.worker_lifecycle.pipeline_process_liveness",
        return_value="alive",
    ):
        busy_res = teardown_pipeline_seat(
            world.config,
            td_path,
            td_rec,
            PipelineTeardownOptions(
                reason="retire",
                interrupt_turn=False,
                host=host,
                intent=Retirement(
                    caller="manager",
                    caller_agent_id="mgr-1",
                    reason="cleanup",
                    detail="Retire busy seat.",
                ),
            ),
        )
    tc.assertEqual(
        (busy_res.ok, busy_res.status, busy_res.held_cleared), (False, "agent-in-turn", False)
    )
    tc.assertNotIn("retireIntent", json.loads(td_path.read_text(encoding="utf-8")))
    _assert_delayed_cas_and_rebuild(tc, world, idx_path)
    _assert_missing_recipient_journal_suppression(tc, world, idx_path)


def _assert_delayed_cas_and_rebuild(tc: unittest.TestCase, world: _World, idx_path: Path) -> None:
    # Delayed old registration and startup rebuild never overwrite a newer generation B.
    gen_p, gen_a = _write_pipeline_receipt(
        world, path=world.root / "gen-cas.json", status="running"
    )
    tc.assertTrue(register_pipeline_recovery_path(world.config.coordination_root, gen_p, gen_a))
    _archive_receipt(gen_p, gen_a)
    gen_b = {**gen_a, "requestId": str(uuid.uuid4()), "agentId": str(uuid.uuid4())}
    tc.assertTrue(PipelineSeatStore.create_new(gen_p, gen_b))
    tc.assertTrue(register_pipeline_recovery_path(world.config.coordination_root, gen_p, gen_b))
    tc.assertFalse(register_pipeline_recovery_path(world.config.coordination_root, gen_p, gen_a))
    tc.assertEqual(
        _read_recovery_index(idx_path)[gen_p.resolve().as_posix()]["agentId"], gen_b["agentId"]
    )
    reb_p = _receipt_path(
        world.config, RoleSelection.model_validate({**world.base_sel, "role": "curator"})
    )
    _, reb_a = _write_pipeline_receipt(world, path=reb_p, status="running")
    reb_b = {**reb_a, "requestId": str(uuid.uuid4()), "agentId": str(uuid.uuid4())}
    from agents_remember.cli.pipeline import recovery_index as ridx  # noqa: PLC0415

    orig_read, swapped = ridx._read_live_receipt_safe, {"done": False}

    def _race_read(path: Path) -> tuple[str, dict[str, Any] | None]:
        res = orig_read(path)
        if path.resolve() == reb_p.resolve() and not swapped["done"]:
            swapped["done"] = True
            _archive_receipt(reb_p, reb_a)
            PipelineSeatStore.create_new(reb_p, reb_b)
            register_pipeline_recovery_path(world.config.coordination_root, reb_p, reb_b)
        return res

    with patch.object(ridx, "_read_live_receipt_safe", side_effect=_race_read):
        rebuild_pipeline_recovery_index(world.config)
    tc.assertEqual(
        _read_recovery_index(idx_path)[reb_p.resolve().as_posix()]["agentId"], reb_b["agentId"]
    )


def _assert_missing_recipient_journal_suppression(
    tc: unittest.TestCase, world: _World, idx_path: Path
) -> None:
    # 20 due missing-recipient ticks produce exactly 1 JSONL row (constant bytes), then resume cleanly.
    state_root = world.root / "xdg-state-f13"
    with patch.dict(os.environ, {"XDG_STATE_HOME": state_root.as_posix()}):
        mp, mrec = _write_pipeline_receipt(
            world, path=world.root / "f13-missing.json", status="completed"
        )
        jp = pipeline_journal_path(mrec["agentId"], mrec["requestId"])
        mrec["observerJournalPath"] = jp.as_posix()
        attach_candidate_handoff_intent(
            mrec, code_tree="a" * 40, memory_tree="b" * 40, report_path="report.md"
        )
        mp.write_text(json.dumps(mrec, indent=2), encoding="utf-8")
        idx_path.unlink(missing_ok=True)
        register_pipeline_recovery_path(world.config.coordination_root, mp, mrec)

        class _Clock:
            cur = datetime.now(UTC)

            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                del tz
                return cls.cur

            @classmethod
            def fromisoformat(cls, raw: str) -> datetime:
                return datetime.fromisoformat(raw)

        with (
            patch(
                "agents_remember.cli.pipeline.delivery_intents.resolve_live_reviewer_recipient",
                return_value=ResolvedRecipient("missing"),
            ),
            patch(
                "agents_remember.cli.pipeline.delivery_intents.resolve_live_manager_recipient",
                return_value=ResolvedRecipient("missing"),
            ),
            patch("agents_remember.cli.pipeline.delivery_intents.datetime", _Clock),
            patch("agents_remember.cli.pipeline.recovery_index.datetime", _Clock),
        ):
            sizes: list[tuple[int, int]] = []
            for tick in range(1, 21):
                _Clock.cur += timedelta(hours=1)
                recover_pipeline_seats_tick(world.config)
                if tick in (1, 10, 20):
                    sizes.append((len(jp.read_bytes().splitlines()), jp.stat().st_size))
            tc.assertEqual([rows for rows, _ in sizes], [1, 1, 1])
            tc.assertEqual(len({sz for _, sz in sizes}), 1)
            mid = PipelineSeatStore.read_locked(mp)
            assert mid is not None
            tc.assertEqual(mid["pipelineDeliveries"][0]["backoffCount"], 20)
        _write_seat(world, "reviewer", world.base_sel, str(uuid.uuid4()))
        _Clock.cur += timedelta(hours=1)
        with (
            _patch_host(_HostStub()),
            patch("agents_remember.cli.pipeline.delivery_intents.datetime", _Clock),
            patch("agents_remember.cli.pipeline.recovery_index.datetime", _Clock),
        ):
            recover_pipeline_seats_tick(world.config)
        resumed = PipelineSeatStore.read_locked(mp)
        assert resumed is not None
        tc.assertEqual(resumed["pipelineDeliveries"][0]["state"], "accepted")
        tc.assertEqual(len(jp.read_bytes().splitlines()), 2)


@pytest.mark.integration
class CuratorPipelineR100EdgeIntegrationTests(unittest.TestCase):
    """End-to-end edge integration proofs for standalone, authority_mismatch, CS-6, and Seam 1."""

    def test_f1_f2_f3_f4_standalone_authority_sweep_and_cs6_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            world = _make_world(Path(tmp))
            with self.subTest(
                "F1 standalone Dashboard, F2 authority_mismatch, F3 sweep non-clobber"
            ):
                _assert_f1_f2_f3_standalone_authority_and_sweep(self, world)
            with self.subTest("F4 CS-6 index cap 256, rotation, backoff quiescence, reclamation"):
                _assert_f4_cs6_cap_rotation_quiescence_and_reclamation(self, world)
            with self.subTest(
                "CAS recovery generation protection, pending-conflict non-stop, dangling retireIntent clear"
            ):
                _assert_cas_recovery_and_teardown_lifecycle_proofs(self, world)

    def test_f6_f7_f8_delivery_semantics_concurrency_termination_and_p1_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            world = _make_world(Path(tmp))
            mgr_id, rev_id = str(uuid.uuid4()), str(uuid.uuid4())
            mgr_path, _ = _write_seat(
                world, "manager", {"masterDocumentRef": world.master_ref}, mgr_id
            )
            rev_path, rev_rec = _write_seat(world, "reviewer", world.base_sel, rev_id)
            host = _HostStub()
            with self.subTest("F6 terminal lines & F7 permission-pending"):
                _assert_f6_terminal_lines_and_f7_semantics(self, world, rev_path, rev_rec, host)
            with self.subTest("F7 thread race, uncertain exception, F8 SIGTERM commit"):
                _assert_f7_race_and_f8_termination(self, world, (mgr_id, rev_id), host)
            with self.subTest("crash before send, late R1, split Mgr/Rev, spawn_abandoned, held"):
                _assert_p1_remaining_gaps(self, world, mgr_path, (mgr_id, rev_id), host)

    def test_f5_f9_f10_seam1_replay_warnings_level_precedence_and_pre_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            world = _make_world(Path(tmp))
            sel = {**world.base_sel, "role": "curator"}
            step_up_cfg = {
                "harness": "antigravity-acp",
                "model": "gemini-4-neon-high",
                "mode": "auto",
            }
            env = _write_settings(world.root / "p2", _base_settings(step_up=step_up_cfg))
            with self.subTest("F5 hosted replay under changed settings & F9 fallback/warning"):
                _assert_f5_replay_and_f9_warnings(self, world, sel, env)
            with self.subTest("F10 Seam 1 start_execution, pre-mutation refusal, rolesPerLevel"):
                _assert_seam1_and_level_precedence(self, world, sel, env)
