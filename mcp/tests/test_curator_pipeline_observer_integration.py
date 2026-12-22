"""Integration tests for the foreground Paseo observer chat seat of curator-pipeline."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.cli import role_launch_archive as archive_mod
from agents_remember.cli.paseo_bridge import DAEMON_UNREACHABLE, PaseoBridgeFailure
from agents_remember.cli.paseo_catalog import LauncherCatalog, launcher_options, runnable_harnesses
from agents_remember.cli.paseo_launch import (
    CURATOR_OBSERVER_PROVIDER,
    PASEO_AGENT_KIND,
    StartingAgent,
)
from agents_remember.cli.pipeline import observer_journal, observer_session
from agents_remember.cli.pipeline import recovery_index as pipe_idx
from agents_remember.cli.pipeline.delivery_intents import drain_pipeline_delivery_intents
from agents_remember.cli.pipeline.delivery_ledger import attach_candidate_handoff_intent
from agents_remember.cli.pipeline.observer_journal import (
    ObserverAttachError,
    PipelineJournalWriter,
    journal_writer_for_receipt,
    pipeline_binding_path,
    pipeline_journal_path,
)
from agents_remember.cli.pipeline.observer_session import (
    RepairRoundObserverRequest,
    _AttachAttempt,
    _degraded_headless_outcome,
    apply_observer_outcome_to_receipt,
    commit_observer_attachment_to_receipt,
    ensure_pipeline_observer,
    reconfirm_observer_for_repair_round,
)
from agents_remember.cli.pipeline.observer_settlement import (
    ObserverRollbackRequest,
    persist_observer_create_uncertain,
    preview_outer_observer_debt,
    rollback_or_mark_uncertain,
    settle_outer_observer_seat,
)
from agents_remember.cli.pipeline.repair import handle_pipeline_completed_message
from agents_remember.cli.pipeline.seat_store import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    ObserverState,
    PipelineSeatStore,
    SeatIdentityGuard,
)
from agents_remember.cli.role_launch_archive import LeafAgentArchive
from agents_remember.cli.role_message_delivery import _Refused
from agents_remember.controlplane.held_store_discovery import EXECUTIONS_DIRECTORY
from agents_remember.kernel.primitives.control_vocabulary import BRIDGE_TIMEOUT
from agents_remember.kernel.primitives.paseo_runtime_settings import PaseoRuntimeSettings
from agents_remember.models.curation_pipeline import LLMCallResult
from agents_remember.models.host.port import AgentReading, SeatArchiveReply
from agents_remember.models.role_agents import RoleMessageCall
from agents_remember.serving.paseo.paseo_plugin_files import publish_role_agent, read_role_agents
from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS
from curation_pipeline_repair_fixtures import (
    make_review_state,
    setup_block_auth_world,
    write_mem_state,
)
from test_curator_pipeline_routing import _make_leaf_fixture

pytestmark = pytest.mark.integration


def _fake_paseo_runtime(root: Path) -> PaseoRuntimeSettings:
    return PaseoRuntimeSettings(
        install_prefix=root / "paseo-prefix",
        home=root / "paseo-home",
        listen="127.0.0.1:19786",
        embed=(),
        providers={},
    )


def _sample_pipeline_receipt(
    root: Path,
    *,
    profile_kind: str = "openai_compatible",
    agent_id: str | None = None,
    request_id: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    aid = agent_id or str(uuid.uuid4())
    rid = request_id or str(uuid.uuid4())
    rpath = root / "receipts" / f"curator-{rid}.json"
    rpath.parent.mkdir(parents=True, exist_ok=True)
    receipt: dict[str, Any] = {
        "schema": "ar-role-execution/v1",
        "requestId": rid,
        "role": "curator",
        "status": "starting",
        "agentId": aid,
        "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
        "selection": {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        },
        "pipelineProfile": "LocalQwen" if profile_kind == "openai_compatible" else "CloudClaude",
        "hostAgentExists": False,
        "heldStoreGeneration": 0,
        "innerSeatIds": [],
        "uncertainInnerSeatIds": [],
        "execution": {"kind": GUIDED_PIPELINE_EXECUTION_KIND, "agentId": aid},
        "workspace": {"path": (root / "leaf-group").as_posix()},
        "pipelineLaunchSpec": {
            "profileName": "LocalQwen" if profile_kind == "openai_compatible" else "CloudClaude",
            "profileKind": profile_kind,
            "leafId": "261210-DM-L1",
            "worktreeGroup": (root / "leaf-group").as_posix(),
            "observerWorkspace": {"cwd": (root / "leaf-group").as_posix()},
            "observerTitle": "Curator · 261210-DM-L1",
            "observerLabels": {"ar.role": "curator", "ar.request-id": rid},
        },
        "report": {
            "path": (root / "report.md").as_posix(),
            "canonicalPath": (root / "report.md").as_posix(),
        },
    }
    rpath.write_text(json.dumps(receipt), encoding="utf-8")
    return rpath, receipt


class _FakeBridgeHost:
    def __init__(self, *, server_id: str = "srv-test", workspace_id: str = "ws-leaf-1") -> None:
        self.server_id = server_id
        self.workspace_id = workspace_id
        self.agents: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.archive_calls: list[str] = []
        self.readback_present = True
        self.create_status = "idle"
        self.fail_create_with: Exception | None = None
        self.fail_create_seq: list[Exception] = []
        self.fail_get_with: Exception | None = None
        self.fail_resume_with: Exception | None = None
        self.fail_has_event_with: Exception | None = None
        self.refuse_archive = False

    def _agent_create(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.fail_create_seq:
            raise self.fail_create_seq.pop(0)
        if self.fail_create_with is not None:
            raise self.fail_create_with
        aid = str(payload["agentId"])
        agent = {
            "id": aid,
            "provider": payload["provider"],
            "workspaceId": payload["workspaceId"],
            "title": payload.get("title"),
            "labels": payload.get("labels") or {},
            "status": self.create_status,
            "archivedAt": None,
        }
        self.agents[aid] = agent
        return {"serverId": self.server_id, "existing": False, "agent": dict(agent)}

    def _agent_has_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.fail_has_event_with is not None:
            raise self.fail_has_event_with
        agent = self.agents.get(str(payload["agentId"]))
        if not agent:
            return {"serverId": self.server_id, "present": False, "status": "not-found"}
        return {
            "serverId": self.server_id,
            "present": self.readback_present,
            "status": agent["status"],
        }

    def bridge_call(
        self, _config: Any, command: str, payload: dict[str, Any], **_kw: Any
    ) -> dict[str, Any]:
        self.calls.append((command, dict(payload)))
        if command == "workspace-open":
            return {"serverId": self.server_id, "workspace": {"id": self.workspace_id}}
        if command == "agent-create":
            return self._agent_create(payload)
        if command == "agent-get":
            if self.fail_get_with is not None:
                raise self.fail_get_with
            agent = self.agents.get(str(payload["agentId"]))
            return {"serverId": self.server_id, "agent": dict(agent) if agent else None}
        if command == "agent-resume":
            if self.fail_resume_with is not None:
                raise self.fail_resume_with
            aid = str(payload["agentId"])
            if aid in self.agents:
                self.agents[aid]["status"] = "idle"
            return {
                "serverId": self.server_id,
                "agent": dict(self.agents[aid]) if aid in self.agents else None,
                "resume": {"attempted": True, "resumed": aid in self.agents},
            }
        if command == "agent-has-event":
            return self._agent_has_event(payload)
        raise AssertionError(f"unexpected bridge command: {command}")

    def archive_seat(self, _config: Any, agent_id: str) -> SeatArchiveReply:
        self.archive_calls.append(agent_id)
        if self.refuse_archive:
            return SeatArchiveReply(agent_id, True, False, False, "refused", "refused")
        if agent_id in self.agents:
            self.agents[agent_id]["archivedAt"] = "2026-12-17T00:00:00Z"
            return SeatArchiveReply(
                agent_id=agent_id,
                found=True,
                archived=True,
                already_archived=False,
                reason=None,
                text="archived",
            )
        return SeatArchiveReply(
            agent_id=agent_id,
            found=False,
            archived=False,
            already_archived=False,
            reason=None,
            text="not-found",
        )

    def probe_seat(self, _config: Any, agent_id: str, _timeout: float) -> AgentReading:
        agent = self.agents.get(agent_id)
        if not agent:
            return AgentReading(reachable=True, found=False, archived=False)
        return AgentReading(reachable=True, found=True, archived=bool(agent.get("archivedAt")))


def test_observer_attach_confirm_degraded_local_and_leaf_close_rollback() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, _ref, _contract, _task_dir = _make_leaf_fixture(root)
        runtime = _fake_paseo_runtime(root)
        state_home = root / "state"
        host = _FakeBridgeHost()

        with (
            patch.dict(os.environ, {"XDG_STATE_HOME": state_home.as_posix()}),
            patch(
                "agents_remember.cli.pipeline.observer_session.configured_paseo_runtime",
                return_value=runtime,
            ),
            patch(
                "agents_remember.cli.pipeline.observer_session.bridge_call",
                side_effect=host.bridge_call,
            ),
            patch("agents_remember.cli.pipeline.observer_session.host_port", return_value=host),
        ):
            rpath, receipt = _sample_pipeline_receipt(root, profile_kind="openai_compatible")
            outcome = ensure_pipeline_observer(
                config, rpath, receipt, intake_mode="standalone-dashboard"
            )
            assert outcome.attached is True
            assert outcome.degraded_headless is False
            assert outcome.execution["kind"] == PASEO_AGENT_KIND
            assert outcome.journal_path is not None and outcome.journal_path.is_file()
            assert outcome.binding_path is not None and outcome.binding_path.is_file()
            committed = commit_observer_attachment_to_receipt(config, rpath, receipt, outcome)
            assert committed["hostAgentExists"] is True
            assert committed["execution"]["kind"] == PASEO_AGENT_KIND
            assert committed["executionKind"] == GUIDED_PIPELINE_EXECUTION_KIND

            # Leaf closed while opening observer -> archives observer & removes refused artifacts.
            rpath2, receipt2 = _sample_pipeline_receipt(root, profile_kind="openai_compatible")
            outcome2 = ensure_pipeline_observer(
                config, rpath2, receipt2, intake_mode="reviewer-checked"
            )
            assert outcome2.attached is True
            closed_rec = {**receipt2, "leafArchive": {"closing": True}}
            rpath2.write_text(json.dumps(closed_rec), encoding="utf-8")
            with pytest.raises(ObserverAttachError) as err:
                commit_observer_attachment_to_receipt(config, rpath2, receipt2, outcome2)
            assert err.value.code == "leaf_closed_during_observer_open"
            assert host.agents[receipt2["agentId"]]["archivedAt"] is not None
            assert outcome2.journal_path is not None and not outcome2.journal_path.exists()
            assert outcome2.binding_path is not None and not outcome2.binding_path.exists()

            # Paseo reachable + readback failure -> fails closed and cleans up observer/artifacts.
            host.readback_present = False
            rpath3, receipt3 = _sample_pipeline_receipt(root, profile_kind="openai_compatible")
            with (
                patch(
                    "agents_remember.cli.pipeline.observer_session.OBSERVER_READBACK_TIMEOUT_SECONDS",
                    0.05,
                ),
                patch(
                    "agents_remember.cli.pipeline.observer_session.OBSERVER_READBACK_POLL_SECONDS",
                    0.01,
                ),
                pytest.raises(ObserverAttachError) as err3,
            ):
                ensure_pipeline_observer(config, rpath3, receipt3)
            assert err3.value.code == "observer_readback_timeout"
            assert host.agents[receipt3["agentId"]]["archivedAt"] is not None
            assert not pipeline_journal_path(receipt3["agentId"], receipt3["requestId"]).exists()
            assert not pipeline_binding_path(receipt3["agentId"]).exists()

            # Local openai_compatible + real DAEMON_UNREACHABLE -> degrades headless.
            host.readback_present = True
            host.fail_create_with = PaseoBridgeFailure(
                DAEMON_UNREACHABLE,
                "The Paseo daemon cannot be reached: that home has no daemon identity yet",
            )
            rpath4, receipt4 = _sample_pipeline_receipt(root, profile_kind="openai_compatible")
            degraded = ensure_pipeline_observer(config, rpath4, receipt4)
            assert degraded.attached is False
            assert degraded.degraded_headless is True
            assert degraded.warning is not None
            assert degraded.execution["kind"] == GUIDED_PIPELINE_EXECUTION_KIND

            # host_seat + real DAEMON_UNREACHABLE -> fails closed.
            rpath5, receipt5 = _sample_pipeline_receipt(root, profile_kind="host_seat")
            with pytest.raises(ObserverAttachError):
                ensure_pipeline_observer(config, rpath5, receipt5)

            _assert_post_create_failure_rollback_and_no_degradation(root, config, host)


def _assert_post_create_failure_rollback_and_no_degradation(
    root: Path, config: Any, host: _FakeBridgeHost
) -> None:
    # 1) Thrown readback (even with "connected" in prose) rolls back exact ID & refuses.
    host.fail_create_with = None
    host.refuse_archive = False
    host.archive_calls.clear()
    host.fail_has_event_with = PaseoBridgeFailure(
        "paseo_timeline_unreadable", "connected timeline unreadable"
    )
    rp_err, rec_err = _sample_pipeline_receipt(root, profile_kind="openai_compatible")
    with pytest.raises(ObserverAttachError) as thrown_err:
        ensure_pipeline_observer(config, rp_err, rec_err)
    assert thrown_err.value.code == "paseo_timeline_unreadable"
    assert thrown_err.value.create_uncertain is False
    assert host.archive_calls == [rec_err["agentId"]]
    assert host.agents[rec_err["agentId"]]["archivedAt"] is not None

    # 2) Negative readback + refused rollback retains create_uncertain & NEVER degrades headless.
    host.fail_has_event_with = None
    host.readback_present = False
    host.refuse_archive = True
    host.archive_calls.clear()
    rp_neg, rec_neg = _sample_pipeline_receipt(root, profile_kind="openai_compatible")
    with (
        patch(
            "agents_remember.cli.pipeline.observer_session.OBSERVER_READBACK_TIMEOUT_SECONDS", 0.05
        ),
        patch("agents_remember.cli.pipeline.observer_session.OBSERVER_READBACK_POLL_SECONDS", 0.01),
        pytest.raises(ObserverAttachError) as neg_err,
    ):
        ensure_pipeline_observer(config, rp_neg, rec_neg)
    assert neg_err.value.code == "observer_readback_timeout"
    assert neg_err.value.create_uncertain is True
    assert neg_err.value.attempt_id
    assert host.archive_calls == [rec_neg["agentId"]]
    saved_neg = PipelineSeatStore.read_locked(rp_neg)
    assert saved_neg is not None
    assert ObserverState.from_receipt(saved_neg).status == "create_uncertain"

    # 3) Thrown resume & parentless retry timeout keep rollback/debt and never degrade.
    _assert_post_create_resume_and_retry_timeout(root, config, host)


def _assert_post_create_resume_and_retry_timeout(
    root: Path, config: Any, host: _FakeBridgeHost
) -> None:
    host.readback_present = True
    host.refuse_archive = False
    host.create_status = "closed"
    host.fail_resume_with = PaseoBridgeFailure("paseo_call_failed", "resume failed")
    host.archive_calls.clear()
    rp_res, rec_res = _sample_pipeline_receipt(root, profile_kind="openai_compatible")
    with pytest.raises(ObserverAttachError) as res_err:
        ensure_pipeline_observer(config, rp_res, rec_res)
    assert res_err.value.code == "paseo_call_failed"
    assert host.archive_calls == [rec_res["agentId"]]

    host.create_status = "idle"
    host.fail_resume_with = None
    host.refuse_archive = True
    host.archive_calls.clear()
    host.fail_create_seq = [
        PaseoBridgeFailure("paseo_call_failed", "parent agent missing"),
        PaseoBridgeFailure(BRIDGE_TIMEOUT, "retry timed out"),
    ]
    rp_to, rec_to = _sample_pipeline_receipt(root, profile_kind="openai_compatible")
    rec_to["parentAgentId"] = "dead-parent"
    rp_to.write_text(json.dumps(rec_to), encoding="utf-8")
    with pytest.raises(ObserverAttachError) as to_err:
        ensure_pipeline_observer(config, rp_to, rec_to)
    assert to_err.value.code == "observer_create_uncertain"
    assert to_err.value.create_uncertain is True
    assert host.archive_calls == [rec_to["agentId"]]
    saved_to = PipelineSeatStore.read_locked(rp_to)
    assert saved_to is not None
    assert ObserverState.from_receipt(saved_to).status == "create_uncertain"
    host.refuse_archive = False


def test_repair_round_reconfirms_idle_reaped_observer_and_preserves_budget_on_host_down() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, task_dir, cur_path, cur_receipt, mem_tree, _verdict_file, _report_path = (
            setup_block_auth_world(root)
        )
        runtime = _fake_paseo_runtime(root)
        state_home = root / "state"
        host = _FakeBridgeHost()
        cur_receipt["pipelineLaunchSpec"]["profileKind"] = "host_seat"
        cur_receipt["hostAgentExists"] = True
        cur_path.write_text(json.dumps(cur_receipt), encoding="utf-8")
        write_mem_state(task_dir, make_review_state(mem_tree, actionable=True))
        rev_sender = StartingAgent("rev-1", "reviewer", "261210-DM-L1")
        call = RoleMessageCall(text="Memory review BLOCK MF-1", agent_id=cur_receipt["agentId"])

        with (
            patch.dict(os.environ, {"XDG_STATE_HOME": state_home.as_posix()}),
            patch(
                "agents_remember.cli.pipeline.observer_session.configured_paseo_runtime",
                return_value=runtime,
            ),
            patch(
                "agents_remember.cli.pipeline.observer_session.bridge_call",
                side_effect=host.bridge_call,
            ),
        ):
            # 1) host_seat Paseo unreachable refuses BEFORE _admit_repair_under_lock without spending round/trigger.
            host.fail_get_with = PaseoBridgeFailure("paseo_unreachable", "daemon offline")
            with pytest.raises(_Refused) as err:
                handle_pipeline_completed_message(config, call, rev_sender, cur_path, cur_receipt)
            assert err.value.refusal == "host-unreachable"
            unchanged = json.loads(cur_path.read_text(encoding="utf-8"))
            assert unchanged["status"] == "completed"
            assert unchanged.get("repairRound", 1) == 1
            assert not unchanged.get("repairTriggersHandled")

            # 2) Idle-reaped closed observer resumes on same agentId & confirms readiness event.
            host.fail_get_with = None
            host.agents[cur_receipt["agentId"]] = {
                "id": cur_receipt["agentId"],
                "provider": CURATOR_OBSERVER_PROVIDER,
                "workspaceId": "ws-leaf-1",
                "labels": {
                    "ar.role": "curator",
                    "ar.request-id": cur_receipt["requestId"],
                    "ar.master-ref": "demo-repo/261210_demo/task.json",
                    "ar.task-ref": "demo-repo/261210_demo/01_leaf.json",
                },
                "status": "closed",
                "archivedAt": None,
            }
            outcome = reconfirm_observer_for_repair_round(
                config,
                cur_path,
                cur_receipt,
                RepairRoundObserverRequest(
                    review_round=1,
                    next_repair_round=2,
                    findings=("MF-1",),
                    sender_id="rev-1",
                ),
            )
            assert outcome.attached is True
            assert host.agents[cur_receipt["agentId"]]["status"] == "idle"
            assert any(cmd == "agent-resume" for cmd, _ in host.calls)
            assert any(cmd == "agent-has-event" for cmd, _ in host.calls)

            # 3) Local Paseo-down repair fallback preserves attached outer observer & journalPath.
            _assert_local_degraded_repair_preserves_attachment(config, cur_path, cur_receipt, host)


def _assert_local_degraded_repair_preserves_attachment(
    config: Any, cur_path: Path, cur_receipt: dict[str, Any], host: _FakeBridgeHost
) -> None:
    local_receipt: dict[str, Any] = {
        **cur_receipt,
        "hostAgentExists": True,
        "execution": {
            "kind": PASEO_AGENT_KIND,
            "serverId": "srv-test",
            "workspaceId": "ws-leaf-1",
            "agentId": cur_receipt["agentId"],
        },
        "pipelineLaunchSpec": {
            **cur_receipt["pipelineLaunchSpec"],
            "profileKind": "openai_compatible",
        },
    }
    host.fail_get_with = PaseoBridgeFailure("paseo_unreachable", "daemon offline")
    degraded_repair = reconfirm_observer_for_repair_round(
        config,
        cur_path,
        local_receipt,
        RepairRoundObserverRequest(
            review_round=1, next_repair_round=2, findings=("MF-1",), sender_id="rev-1"
        ),
    )
    assert degraded_repair.attached is False
    assert degraded_repair.preserve_existing_attachment is True
    assert degraded_repair.journal_path is not None and degraded_repair.journal_path.is_file()
    apply_observer_outcome_to_receipt(local_receipt, degraded_repair)
    assert local_receipt["hostAgentExists"] is True
    assert local_receipt["execution"]["kind"] == PASEO_AGENT_KIND
    assert local_receipt["journalPath"] == degraded_repair.journal_path.resolve().as_posix()
    assert local_receipt.get("warning")

    # Degraded repair on an existing create_uncertain seat preserves debt & attempt_id.
    uncertain_receipt: dict[str, Any] = {
        **cur_receipt,
        "pipelineLaunchSpec": {
            **cur_receipt["pipelineLaunchSpec"],
            "profileKind": "openai_compatible",
        },
    }
    jpath = pipeline_journal_path(uncertain_receipt["agentId"], uncertain_receipt["requestId"])
    bpath = pipeline_binding_path(uncertain_receipt["agentId"])
    ObserverState(
        "create_uncertain", "first-att", jpath.as_posix(), bpath.as_posix()
    ).apply_to_receipt(uncertain_receipt)
    host.fail_get_with = PaseoBridgeFailure(DAEMON_UNREACHABLE, "daemon offline")
    degraded_unc = reconfirm_observer_for_repair_round(
        config,
        cur_path,
        uncertain_receipt,
        RepairRoundObserverRequest(
            review_round=1, next_repair_round=2, findings=("MF-1",), sender_id="rev-1"
        ),
    )
    assert degraded_unc.degraded_headless is True
    assert degraded_unc.preserve_existing_attachment is True
    apply_observer_outcome_to_receipt(uncertain_receipt, degraded_unc)
    st = ObserverState.from_receipt(uncertain_receipt)
    assert (st.status, st.attempt_id) == ("create_uncertain", "first-att")
    assert uncertain_receipt["hostAgentUncertain"] is True
    assert uncertain_receipt["hostAgentExists"] is False
    # Direct apply with a minimal degraded outcome also preserves create_uncertain + attempt_id.
    apply_observer_outcome_to_receipt(
        uncertain_receipt,
        _degraded_headless_outcome(
            _AttachAttempt("openai_compatible", uncertain_receipt["agentId"]), "offline"
        ),
    )
    st2 = ObserverState.from_receipt(uncertain_receipt)
    assert (st2.status, st2.attempt_id) == ("create_uncertain", "first-att")


def test_outer_observer_archive_tracks_debt_separately_and_preserves_journal() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, ref, contract, task_dir = _make_leaf_fixture(root)
        state_home = root / "state"
        host = _FakeBridgeHost()
        aid = str(uuid.uuid4())
        rid = str(uuid.uuid4())
        host.agents[aid] = {
            "id": aid,
            "provider": CURATOR_OBSERVER_PROVIDER,
            "workspaceId": "ws-leaf-1",
            "status": "idle",
            "archivedAt": None,
        }
        rdir = task_dir / "notes" / "reports" / EXECUTIONS_DIRECTORY
        rdir.mkdir(parents=True, exist_ok=True)
        rpath = rdir / "curator-01_leaf.json"

        with patch.dict(os.environ, {"XDG_STATE_HOME": state_home.as_posix()}):
            jpath = pipeline_journal_path(aid, rid)
            writer = PipelineJournalWriter(jpath, rid)
            writer.append("observer_opening", leafId="261210-DM-L1")
            bpath = pipeline_binding_path(aid)
            bpath.parent.mkdir(parents=True, exist_ok=True)
            bpath.write_text(json.dumps({"agentId": aid, "closed": False}), encoding="utf-8")
            receipt = {
                "schema": "ar-role-execution/v1",
                "requestId": rid,
                "role": "curator",
                "status": "completed",
                "agentId": aid,
                "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
                "hostAgentExists": True,
                "innerSeatIds": [],
                "journalPath": jpath.as_posix(),
                "observerBindingPath": bpath.as_posix(),
                "selection": {
                    "role": "curator",
                    "masterDocumentRef": {
                        "repository": "demo-repo",
                        "path": "261210_demo/task.json",
                    },
                    "taskDocumentRef": ref.model_dump(mode="json"),
                },
                "execution": {
                    "kind": PASEO_AGENT_KIND,
                    "serverId": "srv-test",
                    "workspaceId": "ws-leaf-1",
                    "agentId": aid,
                },
            }
            rpath.write_text(json.dumps(receipt), encoding="utf-8")

            with (
                patch(
                    "agents_remember.cli.pipeline.observer_settlement.host_port",
                    return_value=host,
                ),
                patch("agents_remember.cli.role_launch_archive.host_port", return_value=host),
            ):
                assert preview_outer_observer_debt(config, receipt) is not None
                preview = LeafAgentArchive(config).archive(contract, dry_run=True)
                assert len(preview["owed"]) == 1
                settled = LeafAgentArchive(config).archive(contract, dry_run=False)
                assert settled["owed"] == []
                assert len(settled["archived"]) == 1
                assert host.agents[aid]["archivedAt"] is not None
                assert json.loads(bpath.read_text(encoding="utf-8"))["closed"] is True
                assert jpath.is_file() and "observer_opening" in jpath.read_text(encoding="utf-8")
                assert not list(state_home.rglob("*.lock.lock"))


def test_batch_client_emits_live_call_started_before_completion_and_catalog_hides_observer() -> (
    None
):
    events: list[dict[str, Any]] = []

    class _FakeBackend:
        default_max_tokens = 256
        max_items_per_batch = 4

        def prompt_budget(self) -> int:
            return 4096

        def profile_fingerprint(self) -> dict[str, Any]:
            return {"kind": "fake"}

        def complete_json(self, _req: Any) -> LLMCallResult:
            # Confirm call_started was emitted BEFORE model completion!
            assert any(e["kind"] == "call_started" for e in events)
            return LLMCallResult(
                ok=True,
                parsed_json={"items": []},
                raw_text='{"items":[]}',
                prompt_tokens=100,
                completion_tokens=20,
                cached_tokens=50,
                elapsed_seconds=0.25,
                retries_used=1,
            )

        def close(self) -> None:
            return None

    client = BatchModelClient(
        backend=_FakeBackend(),  # type: ignore[arg-type]
        system_prompt="sys",
        event_sink=SimpleNamespace(emit=lambda ev: events.append(dict(ev))),
    )
    client.call_json(phase="stage1_cards", slice_label="batch_1", user_prompt="hello")
    assert [e["kind"] for e in events] == ["call_started", "call_completed"]
    assert events[1]["retriesUsed"] == 1
    assert events[1]["promptTokens"] == 100

    # Catalog pickers and runnable_harnesses exclude ar-curator-observer.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, _ref, _contract, _task_dir = _make_leaf_fixture(root)
        fake_catalog = LauncherCatalog(
            origin="paseo:test",
            agents=(
                {
                    "id": "claude",
                    "label": "Claude",
                    "models": [{"id": "sonnet", "label": "Sonnet", "efforts": []}],
                },
                {
                    "id": CURATOR_OBSERVER_PROVIDER,
                    "label": "Curator Pipeline Observer",
                    "models": [],
                },
            ),
            discovery={"source": "fresh", "readAt": "2026-12-17T00:00:00Z"},
            model_options="metadata",
        )
        with patch("agents_remember.cli.paseo_catalog.launcher_catalog", return_value=fake_catalog):
            harnesses = runnable_harnesses(config)
            assert harnesses is not None
            assert [h["id"] for h in harnesses] == ["claude"]
            opts = launcher_options(config, {"agent": CURATOR_OBSERVER_PROVIDER}, ("claude",))
            assert opts["roleDefaults"]["available"] is False
            assert "ar-curator-observer" in opts["roleDefaults"]["refusal"]
            assert "antigravity" not in opts["roleDefaults"]["refusal"].lower()
            assert [a["id"] for a in opts["agents"]] == ["claude"]


def test_observer_identity_symlink_open_intent_and_no_autodelete() -> None:
    assert not hasattr(observer_journal, "prune_closed_pipeline_journals")
    assert not hasattr(observer_session, "prune_closed_pipeline_journals")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, _ref, _contract, _task_dir = _make_leaf_fixture(root)
        runtime = _fake_paseo_runtime(root)
        state_home = root / "state"
        with patch.dict(os.environ, {"XDG_STATE_HOME": state_home.as_posix()}):
            _assert_unsafe_id_and_symlink_refusals(root)
            _assert_open_intent_and_identity_mismatches(root, config, runtime)


def _assert_unsafe_id_and_symlink_refusals(root: Path) -> None:
    with pytest.raises(ObserverAttachError) as bad_id:
        pipeline_journal_path("../escape", "req-1")
    assert bad_id.value.code == "observer_invalid_id"
    outside = root / "outside.jsonl"
    outside.write_text("secret\n", encoding="utf-8")
    sym = pipeline_journal_path("11111111-1111-4111-8111-111111111111", "req-sym")
    sym.symlink_to(outside)
    with pytest.raises(ObserverAttachError) as sym_err:
        PipelineJournalWriter(sym, "req-sym").append("observer_opening")
    assert sym_err.value.code == "observer_state_symlink"
    assert (
        journal_writer_for_receipt(
            {
                "journalPath": sym.as_posix(),
                "requestId": "req-sym",
                "agentId": "11111111-1111-4111-8111-111111111111",
            }
        )
        is None
    )


def _assert_open_intent_and_identity_mismatches(
    root: Path, config: Any, runtime: PaseoRuntimeSettings
) -> None:
    host = _FakeBridgeHost()
    rpath, receipt = _sample_pipeline_receipt(root, profile_kind="openai_compatible")
    with (
        patch(
            "agents_remember.cli.pipeline.observer_session.configured_paseo_runtime",
            return_value=runtime,
        ),
        patch(
            "agents_remember.cli.pipeline.observer_session.bridge_call",
            side_effect=host.bridge_call,
        ),
        patch("agents_remember.cli.pipeline.observer_session.host_port", return_value=host),
    ):
        first = ensure_pipeline_observer(config, rpath, receipt)
        second = ensure_pipeline_observer(config, rpath, receipt)
        assert first.opening_event_id and second.opening_event_id
        assert first.opening_event_id != second.opening_event_id
        assert first.journal_path is not None
        rows = [
            json.loads(line)
            for line in first.journal_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert rows[0]["payload"]["openIntentId"] != rows[1]["payload"]["openIntentId"]

        aid = receipt["agentId"]
        req = RepairRoundObserverRequest(1, 2, ("MF-1",), "rev-1")
        host.agents[aid]["labels"] = {"ar.role": "worker"}
        with pytest.raises(ObserverAttachError) as lbl_err:
            reconfirm_observer_for_repair_round(config, rpath, receipt, req)
        assert lbl_err.value.code == "observer_label_mismatch"

        host.agents[aid]["labels"] = receipt["pipelineLaunchSpec"]["observerLabels"]
        host.agents[aid]["cwd"] = (root / "wrong-cwd").as_posix()
        with pytest.raises(ObserverAttachError) as cwd_err:
            reconfirm_observer_for_repair_round(config, rpath, receipt, req)
        assert cwd_err.value.code == "observer_cwd_mismatch"

        host.agents[aid]["cwd"] = receipt["pipelineLaunchSpec"]["observerWorkspace"]["cwd"]
        host.agents[aid]["status"] = "closed"

        def _stuck_resume(_cfg: Any, cmd: str, payload: dict[str, Any], **_kw: Any) -> Any:
            if cmd == "agent-resume":
                return {
                    "serverId": host.server_id,
                    "agent": dict(host.agents[aid]),
                    "resume": {"attempted": True, "resumed": False},
                }
            return host.bridge_call(_cfg, cmd, payload)

        with (
            patch(
                "agents_remember.cli.pipeline.observer_session.bridge_call",
                side_effect=_stuck_resume,
            ),
            pytest.raises(ObserverAttachError) as res_err,
        ):
            reconfirm_observer_for_repair_round(config, rpath, receipt, req)
        assert res_err.value.code == "observer_resume_failed"


def test_bridge_agent_has_event_multipage_object_cursor_pagination() -> None:
    bridge_mjs = (
        Path(__file__).resolve().parents[1] / "src" / "agents_remember" / "cli" / "paseo_bridge.mjs"
    )
    script = f"""
import {{ agentHasEvent }} from {json.dumps(bridge_mjs.resolve().as_uri())};
const pages = [
  {{ entries: [{{ item: {{ type: 'assistant_message', messageId: 'ev-3' }} }}], hasOlder: true, startCursor: {{ epoch: 'ep-1', seq: 3 }} }},
  {{ entries: [{{ item: {{ type: 'assistant_message', messageId: 'ev-2' }} }}], hasOlder: true, startCursor: {{ epoch: 'ep-1', seq: 2 }} }},
  {{ entries: [{{ item: {{ type: 'assistant_message', messageId: 'ev-1' }} }}], hasOlder: false, startCursor: {{ epoch: 'ep-1', seq: 1 }} }},
];
let idx = 0;
const calls = [];
const api = {{
  agents: {{
    ref() {{
      return {{
        async refresh() {{ return {{ agent: {{ id: 'a1', status: 'idle', archivedAt: null }} }}; }},
        timeline: {{
          async refetch(opts) {{ calls.push(opts); return pages[idx++]; }},
        }},
      }};
    }},
  }},
}};
const daemon = {{ getLastServerInfoMessage() {{ return {{ serverId: 'srv-1' }}; }}, getConnectionState() {{ return {{ status: 'connected' }}; }} }};
const found = await agentHasEvent({{ api, daemon }}, {{ agentId: 'a1', eventId: 'ev-1' }});
const dupPages = [
  {{ entries: [], hasOlder: true, startCursor: {{ epoch: 'ep-1', seq: 5 }} }},
  {{ entries: [], hasOlder: true, startCursor: {{ epoch: 'ep-1', seq: 5 }} }},
];
let dupIdx = 0;
const dupApi = {{
  agents: {{
    ref() {{
      return {{
        async refresh() {{ return {{ agent: {{ id: 'a1', status: 'idle', archivedAt: null }} }}; }},
        timeline: {{ async refetch() {{ return dupPages[Math.min(dupIdx++, dupPages.length - 1)]; }} }},
      }};
    }},
  }},
}};
const missing = await agentHasEvent({{ api: dupApi, daemon }}, {{ agentId: 'a1', eventId: 'ev-none' }});
process.stdout.write(JSON.stringify({{ found, callCount: calls.length, missing, dupCalls: dupIdx }}));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=HANG_GUARD_SECONDS,
    )
    out = json.loads(proc.stdout)
    assert out["found"]["present"] is True
    assert out["callCount"] == 3
    assert out["missing"]["present"] is False
    assert out["dupCalls"] == 2


class TestObserverClosingRollbackUncertainDebt(unittest.TestCase):
    """Post-create readback failure during leaf close persists create_uncertain debt cleanly."""

    def test_thrown_readback_during_leaf_close_persists_uncertain_debt_and_settles_exact_id(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, _ref, _contract, _task_dir = _make_leaf_fixture(root)
            runtime = _fake_paseo_runtime(root)
            state_home = root / "state"

            with (
                patch.dict(os.environ, {"XDG_STATE_HOME": state_home.as_posix()}),
                patch(
                    "agents_remember.cli.pipeline.observer_session.configured_paseo_runtime",
                    return_value=runtime,
                ),
            ):
                with self.subTest(
                    "closing during readback persists create_uncertain and requires exact-ID archive"
                ):
                    self._assert_closing_readback_uncertain_debt(root, config)
                with self.subTest(
                    "persist_observer_create_uncertain refuses retired, successor, and stale round"
                ):
                    self._assert_uncertain_refuses_retired_successor_and_round(root, config)

    def _assert_closing_readback_uncertain_debt(self, root: Path, config: Any) -> None:
        rpath, receipt = _sample_pipeline_receipt(root, profile_kind="host_seat")
        aid = receipt["agentId"]
        ref = receipt["selection"]["taskDocumentRef"]
        host = _FakeBridgeHost()
        host.refuse_archive = True

        def _close_and_throw(*_args: Any, **_kwargs: Any) -> bool:
            closed = PipelineSeatStore.transition(
                rpath,
                SeatIdentityGuard.from_receipt(receipt, allow_retire_intent=True),
                lambda cur: {**cur, "leafArchive": {"closing": True, "taskDocumentRef": ref}},
                archive_update=True,
            )
            self.assertTrue(closed.committed)
            raise PaseoBridgeFailure("paseo_timeline_unreadable", "timeline failed")

        with (
            patch(
                "agents_remember.cli.pipeline.observer_session.bridge_call",
                side_effect=host.bridge_call,
            ),
            patch(
                "agents_remember.cli.pipeline.observer_session._wait_for_observer_event",
                side_effect=_close_and_throw,
            ),
            patch("agents_remember.cli.pipeline.observer_session.host_port", return_value=host),
            self.assertRaises(ObserverAttachError) as err_ctx,
        ):
            ensure_pipeline_observer(config, rpath, receipt)

        self.assertEqual(err_ctx.exception.code, "paseo_timeline_unreadable")
        self.assertTrue(err_ctx.exception.create_uncertain)
        self.assertTrue(err_ctx.exception.attempt_id)
        self.assertEqual(host.archive_calls, [aid])
        saved = PipelineSeatStore.read_locked(rpath)
        assert saved is not None
        st = ObserverState.from_receipt(saved)
        self.assertEqual(
            (st.status, st.attempt_id), ("create_uncertain", err_ctx.exception.attempt_id)
        )
        self.assertIs(saved["hostAgentUncertain"], True)
        self.assertIs(saved["hostAgentExists"], False)
        self.assertIs(saved["leafArchive"]["closing"], True)
        self.assertEqual(saved["status"], "starting")

        replies = [
            SeatArchiveReply(aid, False, False, False, None, "not-found"),
            SeatArchiveReply(str(uuid.uuid4()), True, True, False, None, "wrong-id"),
            SeatArchiveReply(aid, True, True, False, None, "archived"),
        ]
        settle_host = SimpleNamespace(archive_seat=lambda _c, _i: replies.pop(0))
        with patch(
            "agents_remember.cli.pipeline.observer_settlement.host_port", return_value=settle_host
        ):
            res_missing = settle_outer_observer_seat(config, rpath, receipt)
            self.assertEqual(
                (res_missing.settled, res_missing.uncertain, res_missing.status),
                (False, True, "create_uncertain"),
            )
            res_wrong = settle_outer_observer_seat(config, rpath, receipt)
            self.assertEqual(
                (res_wrong.settled, res_wrong.uncertain, res_wrong.status),
                (False, True, "create_uncertain"),
            )
            res_exact = settle_outer_observer_seat(config, rpath, receipt)
            self.assertEqual(
                (res_exact.settled, res_exact.uncertain, res_exact.status),
                (True, False, "archived"),
            )
        final = PipelineSeatStore.read_locked(rpath)
        assert final is not None
        self.assertEqual(ObserverState.from_receipt(final).status, "archived")
        self.assertIs(final["leafArchive"]["closing"], True)

    def _assert_uncertain_refuses_retired_successor_and_round(
        self, root: Path, config: Any
    ) -> None:
        state = ObserverState("create_uncertain", "att-refuse")
        rp_ret, rec_ret = _sample_pipeline_receipt(root, profile_kind="host_seat")
        rec_ret["retiredBy"] = {"caller": "manager", "reason": "done", "at": "2026-12-20T00:00:00Z"}
        rp_ret.write_text(json.dumps(rec_ret), encoding="utf-8")
        self.assertFalse(
            persist_observer_create_uncertain(rp_ret, rec_ret, state, allow_closing=True)
        )
        saved_ret = PipelineSeatStore.read_locked(rp_ret)
        assert saved_ret is not None
        self.assertEqual(ObserverState.from_receipt(saved_ret).status, "unattached")

        rp_succ, rec_old = _sample_pipeline_receipt(root, profile_kind="host_seat")
        _, rec_new = _sample_pipeline_receipt(root, profile_kind="host_seat")
        rp_succ.write_text(json.dumps(rec_new), encoding="utf-8")
        refused_host = SimpleNamespace(
            archive_seat=lambda _c, i: SeatArchiveReply(i, True, False, False, "refused", "refused")
        )
        req = ObserverRollbackRequest(rp_succ, rec_old, state, allow_closing=True)
        self.assertFalse(rollback_or_mark_uncertain(config, req, host=refused_host))
        saved_succ = PipelineSeatStore.read_locked(rp_succ)
        assert saved_succ is not None
        self.assertEqual(
            (saved_succ["agentId"], ObserverState.from_receipt(saved_succ).status),
            (rec_new["agentId"], "unattached"),
        )

        rp_rnd, rec_r1 = _sample_pipeline_receipt(root, profile_kind="host_seat")
        rec_r2 = {**rec_r1, "repairRound": 2}
        rp_rnd.write_text(json.dumps(rec_r2), encoding="utf-8")
        self.assertFalse(
            persist_observer_create_uncertain(rp_rnd, rec_r1, state, allow_closing=True)
        )
        saved_r2 = PipelineSeatStore.read_locked(rp_rnd)
        assert saved_r2 is not None
        self.assertEqual(ObserverState.from_receipt(saved_r2).status, "unattached")


class TestDirectArchiveWriteErrorRecovery(unittest.TestCase):
    """Direct leaf-archive retirement write failure retains recovery index through tick & drain."""

    def test_direct_archive_settle_error_retains_registry_and_index_until_replay(self) -> None:
        for mode in ("tick", "drain"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                self._run_direct_archive_write_error_case(Path(tmp), mode)

    def _run_direct_archive_write_error_case(self, root: Path, mode: str) -> None:
        config, ref, contract, task_dir = _make_leaf_fixture(root)
        runtime = _fake_paseo_runtime(root)
        aid, rid = str(uuid.uuid4()), str(uuid.uuid4())
        rpath = task_dir / "notes" / "reports" / EXECUTIONS_DIRECTORY / f"{rid}.json"
        rpath.parent.mkdir(parents=True, exist_ok=True)
        rec: dict[str, Any] = {
            "schema": "ar-role-execution/v1",
            "requestId": rid,
            "role": "curator",
            "status": "completed",
            "agentId": aid,
            "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
            "hostAgentExists": False,
            "heldStoreGeneration": 0,
            "innerSeatIds": [],
            "intakeMode": "reviewer-checked",
            "selection": {
                "role": "curator",
                "masterDocumentRef": {
                    "repository": ref.repository,
                    "path": "261210_demo/task.json",
                },
                "taskDocumentRef": ref.model_dump(mode="json"),
            },
            "workspace": {
                "contractPath": contract.contract_path.as_posix(),
                "lifecycleId": contract.lifecycle_id,
            },
        }
        attach_candidate_handoff_intent(
            rec, code_tree="a" * 40, memory_tree="b" * 40, report_path="r.md"
        )
        self.assertTrue(PipelineSeatStore.create_new(rpath, rec))
        row = {"role": "curator", "task": ref.key, "reportPath": "/r.md"}
        publish_role_agent(runtime.home, aid, row)
        coord = config.coordination_root
        self.assertTrue(pipe_idx.register_pipeline_recovery_path(coord, rpath, rec))
        idx_path, key = pipe_idx.recovery_index_path(coord), str(rpath.resolve())
        is_indexed = lambda: key in pipe_idx._read_recovery_index(idx_path)  # noqa: E731
        is_published = lambda: aid in read_role_agents(runtime.home)  # noqa: E731

        with patch(
            "agents_remember.cli.role_activity.configured_paseo_runtime", return_value=runtime
        ):
            with patch.object(archive_mod, "settle_retirement", side_effect=OSError("disk full")):
                rep = LeafAgentArchive(config).archive(contract, dry_run=False)
            live = PipelineSeatStore.read_locked(rpath)
            assert live is not None
            self.assertEqual(
                (
                    len(rep["owed"]),
                    is_published(),
                    is_indexed(),
                    live.get("retiredBy"),
                    live.get("retireIntent"),
                ),
                (1, True, True, None, None),
            )
            self.assertEqual(live.get("pendingArchiveAgentId"), aid)
            self.assertTrue(pipe_idx.has_unresolved_retirement_debt(live))
            other_head = {**live, "pendingArchiveAgentId": str(uuid.uuid4())}
            self.assertTrue(pipe_idx.has_unresolved_retirement_debt(other_head))
            bare_closing = {**rec, "leafArchive": {"closing": True}}
            self.assertFalse(pipe_idx.has_unresolved_retirement_debt(bare_closing))

            with patch("agents_remember.cli.paseo_role_tools.send_role_message") as send_spy:
                if mode == "tick":
                    self.assertEqual(pipe_idx.recover_pipeline_seats_tick(config), 1)
                else:
                    self.assertIsNone(drain_pipeline_delivery_intents(config, rpath))
            send_spy.assert_not_called()
            self.assertEqual(
                (
                    is_published(),
                    is_indexed(),
                    pipe_idx.register_pipeline_recovery_path(coord, rpath, live),
                ),
                (True, True, True),
            )

            again = LeafAgentArchive(config).archive(contract, dry_run=False)
            settled = PipelineSeatStore.read_locked(rpath)
            assert settled is not None
            self.assertEqual(
                (
                    again["owed"],
                    isinstance(settled.get("retiredBy"), dict),
                    "pendingArchiveAgentId" in settled,
                ),
                ([], True, False),
            )
            self.assertFalse(pipe_idx.has_unresolved_retirement_debt(settled))
            self.assertEqual(
                (
                    is_published(),
                    is_indexed(),
                    pipe_idx.register_pipeline_recovery_path(coord, rpath, settled),
                ),
                (False, False, False),
            )
