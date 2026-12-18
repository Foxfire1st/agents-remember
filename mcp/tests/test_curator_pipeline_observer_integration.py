"""Integration tests for the foreground Paseo observer chat seat of curator-pipeline."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.cli import role_pipeline_chat
from agents_remember.cli.paseo_bridge import PaseoBridgeFailure
from agents_remember.cli.paseo_catalog import LauncherCatalog, launcher_options, runnable_harnesses
from agents_remember.cli.paseo_launch import (
    CURATOR_OBSERVER_PROVIDER,
    PASEO_AGENT_KIND,
    StartingAgent,
)
from agents_remember.cli.role_launch_archive import LeafAgentArchive
from agents_remember.cli.role_message_delivery import _Refused
from agents_remember.cli.role_pipeline_chat import (
    ObserverAttachError,
    PipelineJournalWriter,
    RepairRoundObserverRequest,
    apply_observer_outcome_to_receipt,
    commit_observer_attachment_to_receipt,
    ensure_pipeline_observer,
    journal_writer_for_receipt,
    pipeline_binding_path,
    pipeline_journal_path,
    preview_outer_observer_debt,
    reconfirm_observer_for_repair_round,
)
from agents_remember.cli.role_pipeline_repair import handle_pipeline_completed_message
from agents_remember.cli.role_pipeline_seat import GUIDED_PIPELINE_EXECUTION_KIND
from agents_remember.controlplane.held_store_discovery import EXECUTIONS_DIRECTORY
from agents_remember.kernel.primitives.paseo_runtime_settings import PaseoRuntimeSettings
from agents_remember.models.curation_pipeline import LLMCallResult
from agents_remember.models.host.port import AgentReading, SeatArchiveReply
from agents_remember.models.role_agents import RoleMessageCall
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
        self.readback_present = True
        self.fail_create_with: Exception | None = None
        self.fail_get_with: Exception | None = None

    def bridge_call(
        self, _config: Any, command: str, payload: dict[str, Any], **_kw: Any
    ) -> dict[str, Any]:
        self.calls.append((command, dict(payload)))
        if command == "workspace-open":
            return {"serverId": self.server_id, "workspace": {"id": self.workspace_id}}
        if command == "agent-create":
            if self.fail_create_with is not None:
                raise self.fail_create_with
            aid = str(payload["agentId"])
            agent = {
                "id": aid,
                "provider": payload["provider"],
                "workspaceId": payload["workspaceId"],
                "title": payload.get("title"),
                "labels": payload.get("labels") or {},
                "status": "idle",
                "archivedAt": None,
            }
            self.agents[aid] = agent
            return {"serverId": self.server_id, "existing": False, "agent": dict(agent)}
        if command == "agent-get":
            if self.fail_get_with is not None:
                raise self.fail_get_with
            aid = str(payload["agentId"])
            agent = self.agents.get(aid)
            return {"serverId": self.server_id, "agent": dict(agent) if agent else None}
        if command == "agent-resume":
            aid = str(payload["agentId"])
            if aid in self.agents:
                self.agents[aid]["status"] = "idle"
            return {
                "serverId": self.server_id,
                "agent": dict(self.agents[aid]) if aid in self.agents else None,
                "resume": {"attempted": True, "resumed": aid in self.agents},
            }
        if command == "agent-has-event":
            aid = str(payload["agentId"])
            agent = self.agents.get(aid)
            if not agent:
                return {"serverId": self.server_id, "present": False, "status": "not-found"}
            return {
                "serverId": self.server_id,
                "present": self.readback_present,
                "status": agent["status"],
            }
        raise AssertionError(f"unexpected bridge command: {command}")

    def archive_seat(self, _config: Any, agent_id: str) -> SeatArchiveReply:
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
                "agents_remember.cli.role_pipeline_chat.configured_paseo_runtime",
                return_value=runtime,
            ),
            patch(
                "agents_remember.cli.role_pipeline_chat.bridge_call", side_effect=host.bridge_call
            ),
            patch("agents_remember.cli.role_pipeline_chat.host_port", return_value=host),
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
                    "agents_remember.cli.role_pipeline_chat.OBSERVER_READBACK_TIMEOUT_SECONDS", 0.05
                ),
                patch(
                    "agents_remember.cli.role_pipeline_chat.OBSERVER_READBACK_POLL_SECONDS", 0.01
                ),
                pytest.raises(ObserverAttachError) as err3,
            ):
                ensure_pipeline_observer(config, rpath3, receipt3)
            assert err3.value.code == "observer_readback_timeout"
            assert host.agents[receipt3["agentId"]]["archivedAt"] is not None
            assert not pipeline_journal_path(receipt3["agentId"], receipt3["requestId"]).exists()
            assert not pipeline_binding_path(receipt3["agentId"]).exists()

            # Local openai_compatible + Paseo unreachable -> preserves degraded headless fallback.
            host.readback_present = True
            host.fail_create_with = PaseoBridgeFailure("paseo_unreachable", "daemon down")
            rpath4, receipt4 = _sample_pipeline_receipt(root, profile_kind="openai_compatible")
            degraded = ensure_pipeline_observer(config, rpath4, receipt4)
            assert degraded.attached is False
            assert degraded.degraded_headless is True
            assert degraded.warning is not None
            assert degraded.execution["kind"] == GUIDED_PIPELINE_EXECUTION_KIND

            # host_seat + Paseo unreachable -> fails closed.
            rpath5, receipt5 = _sample_pipeline_receipt(root, profile_kind="host_seat")
            with pytest.raises(ObserverAttachError):
                ensure_pipeline_observer(config, rpath5, receipt5)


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
                "agents_remember.cli.role_pipeline_chat.configured_paseo_runtime",
                return_value=runtime,
            ),
            patch(
                "agents_remember.cli.role_pipeline_chat.bridge_call", side_effect=host.bridge_call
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
                patch("agents_remember.cli.role_pipeline_chat.host_port", return_value=host),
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
    assert not hasattr(role_pipeline_chat, "prune_closed_pipeline_journals")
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
            "agents_remember.cli.role_pipeline_chat.configured_paseo_runtime", return_value=runtime
        ),
        patch("agents_remember.cli.role_pipeline_chat.bridge_call", side_effect=host.bridge_call),
        patch("agents_remember.cli.role_pipeline_chat.host_port", return_value=host),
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
            patch("agents_remember.cli.role_pipeline_chat.bridge_call", side_effect=_stuck_resume),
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
        timeout=10,
    )
    out = json.loads(proc.stdout)
    assert out["found"]["present"] is True
    assert out["callCount"] == 3
    assert out["missing"]["present"] is False
    assert out["dupCalls"] == 2
