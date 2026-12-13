"""Hermetic tests for Sender B, twin ordinary launch retry, and all 5 callers / 6 sites."""

from __future__ import annotations

import json
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agents_remember.cli import (
    developer_delivery,
    held_reset_delivery,
    paseo_role_tools,
    role_held_messages,
    role_launch_confirmation,
)
from agents_remember.cli.developer_delivery import DeveloperDelivery, deliver_or_hold
from agents_remember.cli.held_reset_adoption import adopt_held_resets
from agents_remember.cli.held_reset_delivery import (
    drain_reset_entry,
    finish_reset_entry,
    hold_at_receipt,
)
from agents_remember.cli.paseo_launch import opening_first_message_id
from agents_remember.cli.paseo_role_tools import send_role_message, start_leaf_set
from agents_remember.cli.role_held_messages import (
    _maybe_forget_held_receipt,
    _sweep_receipt,
    apply_drain_to_receipt,
    drain_held,
)
from agents_remember.cli.role_held_migration import (
    finish_migration_post_work,
    record_pending_retry_agent,
)
from agents_remember.cli.role_held_store import (
    MIGRATION,
    PENDING_RETRY_AGENT_ID,
    MigrationPostWork,
    held_seat_ref,
)
from agents_remember.cli.role_launch_archive import LeafAgentArchive
from agents_remember.cli.role_launch_outcome import publish_launch_outcome
from agents_remember.cli.role_launch_receipts import (
    _execute_prepared_launch,
    _read_receipt,
    _receipt_path,
    _write_receipt,
)
from agents_remember.cli.role_message_delivery import _Refused
from agents_remember.controlplane.held_reset_index import HeldResetIndex
from agents_remember.controlplane.held_store_layout import (
    HeldMessage,
    held_queue_entries,
    held_queue_receipts,
    hold_message,
    note_held_receipt,
    store_path_for,
)
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.models.role_agents import (
    RoleMessageCall,
    RoleMessageResponse,
    RoleStartSetCall,
)
from agents_remember.models.role_launch import LaunchOutcome
from agents_remember.models.role_launcher import RoleSelection
from paseo_role_tools_test_support import RoleToolsTestCase, binding, selection_of
from test_paseo_launch import ROLE_REFS


def _workspace_path(receipt: dict[str, Any]) -> Path:
    workspace = receipt.get("workspace")
    if isinstance(workspace, dict):
        return Path(str(workspace["path"]))
    return Path(str(workspace))


class RetriedHeldStoreCallersTests(RoleToolsTestCase):
    """Sender B recovery, twin role_launch_outcome retry, and all 5 callers / 6 sites."""

    def setUp(self) -> None:
        super().setUp()
        self.replace(role_launch_confirmation, "BINDING_CONFIRM_WAIT_S", 0.05)
        self.replace(role_launch_confirmation, "BINDING_CONFIRM_POLL_S", 0.005)

    def _receipt_path_for(self, role: str) -> Path:
        selection = RoleSelection.model_validate({"role": role, **ROLE_REFS[role]})
        return _receipt_path(self.config, selection)

    def _receipt_for(self, role: str) -> dict[str, Any]:
        receipt = _read_receipt(self._receipt_path_for(role))
        assert receipt is not None, f"missing receipt for {role}"
        return receipt

    def _reserve_leaf(self) -> tuple[Any, str, Path, Path]:
        manager = binding("manager")
        started = start_leaf_set(
            self.config,
            RoleStartSetCall(request_id=uuid.uuid4(), **selection_of("worker")),
            environment=manager.environment(),
        )
        old_id = started["seats"]["reviewer"]["agentId"]
        path = self._receipt_path_for("reviewer")
        receipt = self._receipt_for("reviewer")
        workspace = _workspace_path(receipt)
        return manager, old_id, path, workspace

    def test_sender_b_receipt_moved_follows_same_request_retry_and_refuses_mismatches(self) -> None:
        manager, old_id, path, workspace = self._reserve_leaf()
        stale_receipt = dict(self._receipt_for("reviewer"))
        creates = 0

        def retry_with_sender_b_message(command: str, _payload: dict[str, Any]) -> None:
            nonlocal creates
            if command != "agent-create":
                return
            creates += 1
            self.runtime.write_server_bindings = creates > 1
            if creates == 2:
                hold_message(
                    workspace,
                    old_id,
                    HeldMessage(
                        sender_line="From worker",
                        sender_agent_id=str(uuid.uuid4()),
                        text="Sender B concurrent message.",
                        reason="held-seat-unopened",
                    ),
                )

        self.runtime.observer = retry_with_sender_b_message
        opened = self.message(manager, agent_id=old_id, text="Sender A opening.")
        new_id = opened["recipientAgentId"]
        self.assertNotEqual(new_id, old_id)

        # Sender B still holds stale_receipt (old_id) and calls drain_held after Sender A moved receipt.
        with self.subTest("same request, generation, workspace, non-closed follows retry"):
            self.runtime.agents[new_id]["status"] = "running"
            followed = drain_held(self.config, path, stale_receipt)
            self.assertEqual(followed["outcome"], "still-held")
            self.assertEqual(followed["liveAgentId"], new_id)

            self.runtime.agents[new_id]["status"] = "idle"
            delivered = drain_held(self.config, path, stale_receipt)
            self.assertEqual(delivered["outcome"], "delivered")
            self.assertEqual(delivered["liveAgentId"], new_id)
            self.assertIn("Sender B concurrent message.", "\n".join(self.received(new_id)))

        with self.subTest("mismatched generation refuses to follow"):
            fresh = self._receipt_for("reviewer")
            fresh["heldStoreGeneration"] = int(stale_receipt.get("heldStoreGeneration", 0)) + 1
            path.write_text(json.dumps(fresh), encoding="utf-8")
            refused = drain_held(self.config, path, stale_receipt)
            self.assertEqual(refused["outcome"], "recipient-archived")

        with self.subTest("mismatched workspace refuses to follow"):
            fresh = self._receipt_for("reviewer")
            fresh["heldStoreGeneration"] = int(stale_receipt.get("heldStoreGeneration", 0))
            if isinstance(fresh.get("workspace"), dict):
                fresh["workspace"] = {
                    **fresh["workspace"],
                    "path": str(self.root / "other-workspace"),
                }
            else:
                fresh["workspace"] = str(self.root / "other-workspace")
            path.write_text(json.dumps(fresh), encoding="utf-8")
            refused = drain_held(self.config, path, stale_receipt)
            self.assertEqual(refused["outcome"], "recipient-archived")

        with self.subTest("closed receipt refuses to follow"):
            fresh = self._receipt_for("reviewer")
            fresh["workspace"] = stale_receipt["workspace"]
            fresh["retiredBy"] = {"caller": "test", "time": "2026-12-12T00:00:00Z"}
            path.write_text(json.dumps(fresh), encoding="utf-8")
            refused = drain_held(self.config, path, stale_receipt)
            self.assertEqual(refused["outcome"], "recipient-archived")

    def test_twin_ordinary_role_start_retry_created_refused_and_no_answer(self) -> None:
        with self.subTest("created migrates start-unfinished rows and queues receipt"):
            _manager, old_id, path, workspace = self._reserve_leaf()
            receipt = self._receipt_for("reviewer")
            receipt["status"] = "starting"
            _write_receipt(path, receipt)
            taken = hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=str(uuid.uuid4()),
                    text="Queued while starting.",
                    reason="start-unfinished",
                ),
            )
            new_id = str(uuid.uuid4())
            effective_call = {
                **receipt["replayRequest"],
                "agent": {**receipt["replayRequest"]["agent"], "agentId": new_id, "prompt": "go"},
            }
            outcome = LaunchOutcome(
                kind="created",
                execution={"agentId": new_id, "status": "running"},
                applied={"id": "codex"},
                effective_launch_call=effective_call,
                binding_confirmation={
                    "status": "confirmed",
                    "retried": True,
                    "archivedAgentIds": [old_id],
                },
            )
            post_work: list[MigrationPostWork] = []
            with exclusive_file_lock(path, "role execution receipt"):
                response = publish_launch_outcome(
                    path,
                    self._receipt_for("reviewer"),
                    receipt["replayRequest"],
                    outcome,
                    post_work=post_work,
                )
            self.assertEqual(response.status_code, 200)
            for item in post_work:
                finish_migration_post_work(self.config, item)
            self.assertFalse(store_path_for(workspace, old_id).exists())
            migrated = json.loads(store_path_for(workspace, new_id).read_text(encoding="utf-8"))
            self.assertEqual([row["id"] for row in migrated["messages"]], [taken["heldMessageId"]])
            self.assertEqual(migrated["messages"][0]["reason"], "recipient-in-turn")
            updated = self._receipt_for("reviewer")
            self.assertEqual((updated["agentId"], updated["heldWaiting"]), (new_id, 1))
            self.assertIn(path, held_queue_receipts(self.config))

        with self.subTest(
            "refused with lost attempt-2 preserves old_id ownership and settles cleanly"
        ):
            self.setUp()
            _manager, old_id, path, workspace = self._reserve_leaf()
            receipt = self._receipt_for("reviewer")
            receipt["status"] = "starting"
            _write_receipt(path, receipt)
            taken = hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=str(uuid.uuid4()),
                    text="Waiting before refusal.",
                    reason="start-unfinished",
                ),
            )
            lost_id = str(uuid.uuid4())
            effective_call = {
                **receipt["replayRequest"],
                "agent": {**receipt["replayRequest"]["agent"], "agentId": lost_id},
            }
            outcome = LaunchOutcome(
                kind="refused",
                code="agent_without_message_lost",
                message="Attempt 2 lost before first message.",
                lost_agent_id=lost_id,
                effective_launch_call=effective_call,
                binding_confirmation={"status": "failed", "reason": "binding-not-registered"},
            )
            with exclusive_file_lock(path, "role execution receipt"):
                response = publish_launch_outcome(
                    path, self._receipt_for("reviewer"), receipt["replayRequest"], outcome
                )
            self.assertEqual(response.status_code, 502)
            updated = self._receipt_for("reviewer")
            self.assertEqual(updated["agentId"], old_id)
            self.assertEqual(updated["pendingArchiveAgentId"], lost_id)
            self.assertFalse(store_path_for(workspace, old_id).exists())
            waiting = updated["heldStoreClosures"]["0"]["waitingMessages"]
            self.assertEqual([row["id"] for row in waiting], [taken["heldMessageId"]])

    def test_twin_ordinary_role_start_retry_no_answer(self) -> None:
        for phase, confirmation in (
            ("create_unopened", None),
            ("open_confirmed", {"status": "confirmed", "retried": True}),
        ):
            with self.subTest(no_answer_phase=phase):
                self.setUp()
                _manager, old_id, path, workspace = self._reserve_leaf()
                receipt = self._receipt_for("reviewer")
                receipt["status"] = "starting"
                receipt.pop("bindingConfirmation", None)
                _write_receipt(path, receipt)
                hold_message(
                    workspace,
                    old_id,
                    HeldMessage(
                        sender_line="From manager",
                        sender_agent_id=str(uuid.uuid4()),
                        text="Waiting across no-answer.",
                        reason="start-unfinished",
                    ),
                )
                retry_id = str(uuid.uuid4())
                effective_call = {
                    **receipt["replayRequest"],
                    "agent": {**receipt["replayRequest"]["agent"], "agentId": retry_id},
                }
                outcome = LaunchOutcome(
                    kind="no-answer",
                    code="paseo_daemon_unreachable",
                    message="Host dropped.",
                    effective_launch_call=effective_call,
                    binding_confirmation=confirmation,
                )
                with exclusive_file_lock(path, "role execution receipt"):
                    response = publish_launch_outcome(
                        path, self._receipt_for("reviewer"), receipt["replayRequest"], outcome
                    )
                self.assertEqual(response.status_code, 202)
                updated = self._receipt_for("reviewer")
                self.assertEqual(updated["status"], "unknown")
                self.assertEqual(updated["agentId"], old_id)
                self.assertEqual(updated[PENDING_RETRY_AGENT_ID], retry_id)
                self.assertEqual(updated["replayRequest"]["agent"]["agentId"], retry_id)
                self.assertTrue(store_path_for(workspace, old_id).is_file())
                if confirmation is None:
                    self.assertNotIn("bindingConfirmation", updated)
                else:
                    self.assertEqual(updated["bindingConfirmation"], confirmation)

    def test_callers_1_2_3_sweep_late_admission_failed_apply_and_recipient_gone(self) -> None:
        with self.subTest(
            "late admission between empty observation and forget keeps receipt queued"
        ):
            _manager, old_id, path, workspace = self._reserve_leaf()
            note_held_receipt(self.config, path)
            entries = dict(held_queue_entries(self.config))
            seen_stamp = entries[path]
            # Simulate a new admission landing after seen_stamp was captured.
            hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=str(uuid.uuid4()),
                    text="Late arrival.",
                    reason="held-seat-unopened",
                ),
            )
            note_held_receipt(self.config, path)
            _maybe_forget_held_receipt(self.config, path, seen_stamp)
            self.assertIn(path, held_queue_receipts(self.config))

        with self.subTest(
            "failed apply logs warning on non-empty ended and sweep does not report delivered"
        ):
            self.setUp()
            _manager, old_id, path, workspace = self._reserve_leaf()
            hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=str(uuid.uuid4()),
                    text="Waiter.",
                    reason="held-seat-unopened",
                ),
            )
            stale_ref = held_seat_ref(
                path, {**self._receipt_for("reviewer"), "agentId": str(uuid.uuid4())}
            )
            with self.assertLogs(role_held_messages.__name__, level="WARNING") as logs:
                applied = apply_drain_to_receipt(
                    path,
                    {
                        "outcome": "delivered",
                        "ended": [{"id": "m1", "senderLine": "s", "senderAgentId": "a"}],
                        "how": "delivered",
                    },
                    expected=stale_ref,
                )
            self.assertFalse(applied)
            self.assertTrue(
                any("Could not apply 1 ended held messages" in line for line in logs.output),
                logs.output,
            )

            with (
                patch.object(
                    role_held_messages,
                    "drain_held",
                    return_value={"outcome": "delivered", "ended": [], "how": "delivered"},
                ),
                patch.object(role_held_messages, "apply_drain_to_receipt", return_value=False),
            ):
                outcome = _sweep_receipt(self.config, path)
            self.assertEqual(outcome, "still-held")

        with self.subTest("_recipient_gone ends waiting rows and records terminal lines"):
            self.setUp()
            manager = binding("manager")
            worker_id = self.start(manager, "worker")["agentId"]
            worker_path = self._receipt_path_for("worker")
            worker_receipt = self._receipt_for("worker")
            workspace = _workspace_path(worker_receipt)
            taken = hold_message(
                workspace,
                worker_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Message for archived worker.",
                    reason="recipient-in-turn",
                ),
            )
            self.runtime.agents[worker_id]["archivedAt"] = "2026-12-12T00:00:00Z"
            result = drain_held(self.config, worker_path, worker_receipt)
            self.assertEqual(result["outcome"], "recipient-gone")
            self.assertEqual([row["id"] for row in result["ended"]], [taken["heldMessageId"]])
            self.assertTrue(
                apply_drain_to_receipt(
                    worker_path, result, expected=held_seat_ref(worker_path, worker_receipt)
                )
            )
            after = self._receipt_for("worker")
            self.assertEqual(after["heldWaiting"], 0)
            self.assertIn(
                taken["heldMessageId"],
                {row["messageId"] for row in after.get("heldMessageLines", [])},
            )

    def test_caller_4_paseo_role_tools_own_id_check_and_seat_lost_refusal(self) -> None:
        manager, old_id, _path, workspace = self._reserve_leaf()
        new_id = str(uuid.uuid4())
        hold_message(
            workspace,
            new_id,
            HeldMessage(
                sender_line="From manager",
                sender_agent_id=manager.agent_id,
                text="Survivor in new store.",
                reason="recipient-in-turn",
            ),
        )
        with self.subTest(
            "opened delivering someone else's id answers held with recipient-in-turn"
        ):
            fake_drain = {
                "outcome": "opened",
                "appliedToReceipt": True,
                "liveAgentId": new_id,
                "endedIds": ["other-message-id"],
                "execution": {"agentId": new_id},
            }
            with patch.object(paseo_role_tools, "drain_held", return_value=fake_drain):
                answer = send_role_message(
                    self.config,
                    RoleMessageCall(agent_id=old_id, text="My surviving message."),
                    environment=manager.environment(),
                )
            self.assertEqual(answer["status"], "held")
            self.assertEqual(answer["heldReason"], "recipient-in-turn")
            self.assertEqual(answer["recipientAgentId"], new_id)
            self.assertEqual(answer["waitingTotal"], 1)

        with self.subTest("partially-delivered answering accepted when own id is in endedIds"):
            self.setUp()
            manager, old_id, _path, _workspace = self._reserve_leaf()
            real_hold = paseo_role_tools.hold_at_receipt
            captured_id: list[str] = []

            def spy_hold(*args: Any, **kwargs: Any) -> dict[str, Any]:
                res = real_hold(*args, **kwargs)
                captured_id.append(str(res["heldMessageId"]))
                return res

            def fake_partial(_cfg: Any, _p: Any, _r: Any) -> dict[str, Any]:
                return {
                    "outcome": "partially-delivered",
                    "appliedToReceipt": True,
                    "liveAgentId": old_id,
                    "endedIds": list(captured_id),
                    "deliveries": [
                        {"ids": list(captured_id), "taken": "started", "messageId": "m-part"}
                    ],
                }

            with (
                patch.object(paseo_role_tools, "hold_at_receipt", side_effect=spy_hold),
                patch.object(paseo_role_tools, "drain_held", side_effect=fake_partial),
            ):
                answer = send_role_message(
                    self.config,
                    RoleMessageCall(agent_id=old_id, text="Delivered in part 1."),
                    environment=manager.environment(),
                )
            self.assertEqual(answer["status"], "accepted")
            self.assertEqual(answer["recipientAgentId"], old_id)

        with self.subTest("seat-lost answers explicit refused and validates model"):
            self.setUp()
            manager, old_id, _path, _workspace = self._reserve_leaf()
            fake_lost = {
                "outcome": "seat-lost",
                "appliedToReceipt": True,
                "liveAgentId": old_id,
                "detail": "Binding never confirmed.",
            }
            with patch.object(paseo_role_tools, "drain_held", return_value=fake_lost):
                answer = send_role_message(
                    self.config,
                    RoleMessageCall(agent_id=old_id, text="Lost open."),
                    environment=manager.environment(),
                )
            self.assertFalse(answer["ok"])
            self.assertEqual((answer["status"], answer["refusal"]), ("refused", "seat-lost"))
            validated = RoleMessageResponse.model_validate(answer)
            self.assertEqual(validated.refusal, "seat-lost")

    def test_caller_5_developer_delivery_own_id_check_and_live_agent_id(self) -> None:
        _manager, old_id, path, _workspace = self._reserve_leaf()
        receipt = self._receipt_for("reviewer")
        new_id = str(uuid.uuid4())
        delivery = DeveloperDelivery(
            config=self.config,
            agent_id=old_id,
            receipt_path=path,
            receipt=receipt,
            first_line="From developer",
            held_text="Check this.",
            payload={"agentId": old_id, "text": "From developer\nCheck this."},
        )

        with self.subTest(
            "survivor after retried open answers held with recipient-in-turn and new_id"
        ):
            fake_drain = {
                "outcome": "opened",
                "appliedToReceipt": True,
                "liveAgentId": new_id,
                "endedIds": ["other-id"],
            }
            with patch.object(developer_delivery, "drain_held", return_value=fake_drain):
                answer = deliver_or_hold(delivery)
            self.assertEqual((answer["state"], answer["reason"]), ("held", "recipient-in-turn"))
            self.assertIn(new_id, answer["detail"])

        with self.subTest("seat-lost raises explicit _Refused('seat-lost')"):
            fake_lost = {
                "outcome": "seat-lost",
                "appliedToReceipt": True,
                "liveAgentId": old_id,
                "detail": "Seat failed twice.",
            }
            with (
                patch.object(developer_delivery, "drain_held", return_value=fake_lost),
                self.assertRaises(_Refused) as raised,
            ):
                deliver_or_hold(delivery)
            self.assertEqual(raised.exception.refusal, "seat-lost")

    def test_caller_6_held_reset_delivery_fenced_rekey_no_obsolete_lock_and_deferred_bypass(
        self,
    ) -> None:
        manager, old_id, path, workspace = self._reserve_leaf()
        reset_at = datetime.now(UTC) + timedelta(minutes=5)

        with self.subTest(
            "retried open re-keys HeldResetIndex onto new_id with zero old_id lock debris"
        ):
            creates = 0

            def retry_with_limited_survivor(command: str, _payload: dict[str, Any]) -> None:
                nonlocal creates
                if command != "agent-create":
                    return
                creates += 1
                self.runtime.write_server_bindings = creates > 1
                if creates == 2:
                    hold_at_receipt(
                        self.config,
                        path,
                        workspace,
                        old_id,
                        HeldMessage(
                            sender_line="From manager",
                            sender_agent_id=manager.agent_id,
                            text="Provider-limited survivor.",
                            reason="provider-limit",
                            limited_until=reset_at.isoformat(),
                        ),
                    )

            self.runtime.observer = retry_with_limited_survivor
            opened = self.message(manager, agent_id=old_id, text="Open seat.")
            new_id = opened["recipientAgentId"]
            self.assertNotEqual(new_id, old_id)
            index = HeldResetIndex(self.config.coordination_root)
            self.assertIsNotNone(index.next_attempt())
            due = index.due_at(reset_at + timedelta(seconds=1))
            self.assertEqual([entry.target.agent_id for entry in due], [new_id])
            self.assertNotIn(MIGRATION, self._receipt_for("reviewer"))
            old_lock = Path(f"{store_path_for(workspace, old_id)}.lock")
            self.assertFalse(old_lock.exists())

            # drain_reset_entry passes expected=apply_ref, and finish_reset_entry leaves zero old lock.
            apply_calls: list[Any] = []
            real_apply = held_reset_delivery.apply_drain_to_receipt

            def spy_apply(*args: Any, **kwargs: Any) -> bool:
                apply_calls.append(kwargs.get("expected"))
                return real_apply(*args, **kwargs)

            self.runtime.agents[new_id]["status"] = "idle"
            with patch.object(held_reset_delivery, "apply_drain_to_receipt", side_effect=spy_apply):
                attempt = drain_reset_entry(self.config, due[0])
            self.assertTrue(attempt.attempted and attempt.delivered)
            self.assertTrue(apply_calls and apply_calls[0] is not None)
            self.assertEqual(apply_calls[0].agent_id, new_id)
            finish_reset_entry(index, due[0], attempt, reset_at + timedelta(minutes=1))
            self.assertFalse(old_lock.exists())
            self.assertIsNone(index.next_attempt())

    def test_caller_6_held_reset_delivery_crash_cut_and_deferred_bypass(self) -> None:
        reset_at = datetime.now(UTC) + timedelta(minutes=5)
        with self.subTest(
            "crash cut pending-reset-rekey recovered by due drain_reset_entry on old_id"
        ):
            self.setUp()
            manager, old_id, path, workspace = self._reserve_leaf()
            new_id = str(uuid.uuid4())
            self.runtime.agents[new_id] = {
                "id": new_id,
                "agentId": new_id,
                "status": "running",
                "received": [],
                "archivedAt": None,
            }
            taken = hold_at_receipt(
                self.config,
                path,
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Limited survivor.",
                    reason="provider-limit",
                    limited_until=reset_at.isoformat(),
                ),
            )
            old_store = json.loads(store_path_for(workspace, old_id).read_text(encoding="utf-8"))
            store_path_for(workspace, new_id).write_text(
                json.dumps(
                    {
                        "schema": old_store["schema"],
                        "agentId": new_id,
                        "messages": old_store["messages"],
                    }
                ),
                encoding="utf-8",
            )
            store_path_for(workspace, old_id).unlink()
            receipt = self._receipt_for("reviewer")
            receipt.update(
                status="running",
                agentId=new_id,
                hostAgentExists=True,
                execution={"agentId": new_id, "status": "running"},
                heldWaiting=1,
            )
            receipt[MIGRATION] = {
                "from": old_id,
                "to": new_id,
                "generation": int(receipt.get("heldStoreGeneration", 0)),
                "claim": "c",
                "survivorIds": [taken["heldMessageId"]],
                "deliveredIds": [],
                "resetRekeyPending": True,
                "phase": "pending-reset-rekey",
            }
            path.write_text(json.dumps(receipt), encoding="utf-8")
            old_lock = Path(f"{store_path_for(workspace, old_id)}.lock")
            old_lock.unlink(missing_ok=True)

            index = HeldResetIndex(self.config.coordination_root)
            stale_entries = index.due_at(reset_at + timedelta(seconds=1))
            self.assertEqual([entry.target.agent_id for entry in stale_entries], [old_id])
            attempt = drain_reset_entry(self.config, stale_entries[0])
            self.assertTrue(attempt.gone)
            self.assertNotIn(MIGRATION, self._receipt_for("reviewer"))
            finish_reset_entry(index, stale_entries[0], attempt, reset_at + timedelta(minutes=1))
            self.assertFalse(old_lock.exists())
            due_after = index.due_at(reset_at + timedelta(seconds=1))
            self.assertEqual([entry.target.agent_id for entry in due_after], [new_id])

        with self.subTest("ordinary deferred open creates no HeldResetIndex entry and no old lock"):
            self.setUp()
            manager, old_id, _path, workspace = self._reserve_leaf()
            opened = self.message(manager, agent_id=old_id, text="Ordinary open.")
            self.assertEqual(opened["status"], "accepted")
            index = HeldResetIndex(self.config.coordination_root)
            self.assertIsNone(index.next_attempt())
            self.assertFalse(Path(f"{store_path_for(workspace, old_id)}.lock").exists())

    def test_adopt_held_resets_enrolls_pending_copy_limited_until(self) -> None:
        reset_at = datetime.now(UTC) + timedelta(minutes=5)
        manager, old_id, path, workspace = self._reserve_leaf()
        new_id = str(uuid.uuid4())
        taken = hold_message(
            workspace,
            old_id,
            HeldMessage(
                sender_line="From manager",
                sender_agent_id=manager.agent_id,
                text="Limited pending-copy survivor.",
                reason="provider-limit",
                limited_until=reset_at.isoformat(),
            ),
        )
        receipt = self._receipt_for("reviewer")
        receipt.update(
            status="running",
            agentId=new_id,
            hostAgentExists=True,
            execution={"agentId": new_id, "status": "running"},
            heldWaiting=1,
        )
        receipt[MIGRATION] = {
            "from": old_id,
            "to": new_id,
            "generation": int(receipt.get("heldStoreGeneration", 0)),
            "claim": "c",
            "survivorIds": [taken["heldMessageId"]],
            "deliveredIds": [],
            "resetRekeyPending": True,
            "phase": "pending-copy",
        }
        path.write_text(json.dumps(receipt), encoding="utf-8")
        index = HeldResetIndex(self.config.coordination_root)
        self.assertIsNone(index.next_attempt())
        adopt_held_resets(self.config, index)
        due = index.due_at(reset_at + timedelta(seconds=1))
        self.assertEqual([entry.target.agent_id for entry in due], [new_id])

    def _leaf_contract(self, workspace: Path) -> Any:
        task_root = self.config.coordination_root / "tasks" / "agents-remember" / "master"
        leaf_doc = json.loads((task_root / "01_leaf.json").read_text(encoding="utf-8"))
        return SimpleNamespace(
            kind="leaf",
            repo_name="agents-remember",
            coordination_root=self.config.coordination_root,
            task_root=task_root,
            leaf_id=str(leaf_doc["id"]),
            worktree_group=workspace,
            contract_path=task_root / "enclosures" / "01_leaf" / "series-contract.md",
            lifecycle_id=None,
        )

    def test_first_message_id_adopts_closed_b_and_rejects_unrelated_turn_without_m1(self) -> None:
        def seed_b(agent_state: dict[str, Any]) -> tuple[str, str, Path, Path, str, str]:
            manager, old_id, path, workspace = self._reserve_leaf()
            retry_id = str(uuid.uuid4())
            m1 = hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Opening M1.",
                    reason="held-seat-unopened",
                ),
            )
            s1 = hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Survivor S1.",
                    reason="held-seat-unopened",
                ),
            )
            store_path = store_path_for(workspace, old_id)
            store = json.loads(store_path.read_text(encoding="utf-8"))
            store["deliveryClaim"] = "held-batch:fake-never-on-paseo"
            store["deliveryClaimAt"] = (datetime.now(UTC) - timedelta(seconds=121)).isoformat()
            store["deliveryClaimIds"] = [m1["heldMessageId"]]
            store_path.write_text(json.dumps(store), encoding="utf-8")
            receipt = self._receipt_for("reviewer")
            receipt["heldOpenPending"] = True
            receipt[PENDING_RETRY_AGENT_ID] = retry_id
            _write_receipt(path, receipt)
            self.runtime.agents[retry_id] = {"id": retry_id, "agentId": retry_id, **agent_state}
            return old_id, retry_id, path, workspace, m1["heldMessageId"], s1["heldMessageId"]

        with self.subTest(
            "closed non-archived B with real <effective_idempotencyKey>:first-message adopts cleanly"
        ):
            _old_id, retry_id, path, workspace, _m1, s1 = seed_b(
                {"status": "closed", "received": [], "archivedAt": None}
            )
            receipt = self._receipt_for("reviewer")
            ref = held_seat_ref(path, receipt)
            real_first_id = opening_first_message_id(
                ref.request_id, ref.agent_id, retry_id, receipt=receipt
            )
            self.assertTrue(real_first_id.endswith(":retry-1:first-message"), real_first_id)
            self.runtime.agents[retry_id]["timeline"] = [real_first_id]
            calls_before = len(self.runtime.calls)
            res = drain_held(self.config, path, receipt)
            self.assertEqual((res["outcome"], res["liveAgentId"]), ("opened", retry_id))
            self.assertFalse(
                any(cmd == "agent-create" for cmd, _p in self.runtime.calls[calls_before:])
            )
            rows = json.loads(store_path_for(workspace, retry_id).read_text(encoding="utf-8"))[
                "messages"
            ]
            self.assertEqual([row["id"] for row in rows], [s1])

        with self.subTest(
            "live B with unrelated user turn without real :first-message ID is NOT treated as delivered"
        ):
            self.setUp()
            old_id, retry_id, path, workspace, m1, s1 = seed_b(
                {
                    "status": "idle",
                    "lastTurn": {"state": "replied", "text": "unrelated reply"},
                    "timeline": ["unrelated-user-turn-id"],
                    "received": [],
                    "archivedAt": None,
                }
            )
            res = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual(res["outcome"], "still-held")
            self.assertEqual(self._receipt_for("reviewer")[PENDING_RETRY_AGENT_ID], retry_id)
            rows = json.loads(store_path_for(workspace, old_id).read_text(encoding="utf-8"))[
                "messages"
            ]
            self.assertEqual([row["id"] for row in rows], [m1, s1])

    def _seed_ordinary_callback_crash(self) -> tuple[str, str, Path, Path, str]:
        manager, old_id, path, workspace = self._reserve_leaf()
        retry_b = str(uuid.uuid4())
        receipt = self._receipt_for("reviewer")
        receipt["status"] = "starting"
        receipt["heldSeat"] = False
        receipt["replayRequest"] = {
            **receipt["replayRequest"],
            "agent": {
                **receipt["replayRequest"]["agent"],
                "agentId": old_id,
                "prompt": receipt["heldOpeningPrompt"],
            },
        }
        _write_receipt(path, receipt)
        waiting = hold_message(
            workspace,
            old_id,
            HeldMessage(
                sender_line="From manager",
                sender_agent_id=manager.agent_id,
                text="Queued while starting.",
                reason="start-unfinished",
            ),
        )
        # Actual on_retry_agent callback state: pendingRetryAgentId=B while replayRequest=A.
        record_pending_retry_agent(held_seat_ref(path, self._receipt_for("reviewer")), retry_b)
        return old_id, retry_b, path, workspace, waiting["heldMessageId"]

    def test_ordinary_retry_pre_publication_crash_reconciles_b_before_stale_a_and_preserves_debt(
        self,
    ) -> None:
        with self.subTest(
            "crash after B live with real :first-message -> replay adopts B -> archive"
        ):
            old_id, retry_b, path, workspace, wait_id = self._seed_ordinary_callback_crash()
            receipt = self._receipt_for("reviewer")
            ref = held_seat_ref(path, receipt)
            self.runtime.agents[retry_b] = {
                "id": retry_b,
                "agentId": retry_b,
                "status": "running",
                "timeline": [
                    opening_first_message_id(ref.request_id, ref.agent_id, retry_b, receipt=receipt)
                ],
                "received": [],
                "archivedAt": None,
            }
            calls_before = len(self.runtime.calls)
            resp = _execute_prepared_launch(self.config, path, receipt)
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(
                any(cmd == "agent-create" for cmd, _p in self.runtime.calls[calls_before:])
            )
            updated = self._receipt_for("reviewer")
            self.assertEqual((updated["status"], updated["agentId"]), ("running", retry_b))
            self.assertFalse(store_path_for(workspace, old_id).exists())
            rows = json.loads(store_path_for(workspace, retry_b).read_text(encoding="utf-8"))[
                "messages"
            ]
            self.assertEqual([row["id"] for row in rows], [wait_id])
            applied = LeafAgentArchive(self.config).archive(
                self._leaf_contract(workspace), dry_run=False
            )
            self.assertEqual((applied["leftAlone"], applied["owed"]), ([], []), applied)
            self.assertIsNotNone(self.runtime.agents[retry_b]["archivedAt"])

        with self.subTest("crash while B absent -> replay preserves B without stale A -> archive"):
            self.setUp()
            _old_id, retry_b, path, workspace, _wait_id = self._seed_ordinary_callback_crash()
            calls_before = len(self.runtime.calls)
            resp = _execute_prepared_launch(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual(resp.status_code, 202)
            self.assertFalse(
                any(cmd == "agent-create" for cmd, _p in self.runtime.calls[calls_before:])
            )
            self.assertEqual(self._receipt_for("reviewer")[PENDING_RETRY_AGENT_ID], retry_b)
            self.runtime.agents[retry_b] = {
                "id": retry_b,
                "agentId": retry_b,
                "status": "running",
                "received": [],
                "archivedAt": None,
            }
            applied = LeafAgentArchive(self.config).archive(
                self._leaf_contract(workspace), dry_run=False
            )
            self.assertEqual((applied["leftAlone"], applied["owed"]), ([], []), applied)
            self.assertIsNotNone(self.runtime.agents[retry_b]["archivedAt"])

        with self.subTest(
            "refusal without lost_agent_id never clears unsettled pendingRetryAgentId"
        ):
            self.setUp()
            _old_id, retry_b, path, workspace, _wait_id = self._seed_ordinary_callback_crash()
            self.runtime.agents[retry_b] = {
                "id": retry_b,
                "agentId": retry_b,
                "status": "running",
                "received": [],
                "archivedAt": None,
            }
            receipt = self._receipt_for("reviewer")
            with exclusive_file_lock(path, "role execution receipt"):
                resp = publish_launch_outcome(
                    path,
                    self._receipt_for("reviewer"),
                    receipt["replayRequest"],
                    LaunchOutcome(kind="refused", code="paseo_bridge_error", message="refused A"),
                )
            self.assertEqual(resp.status_code, 502)
            after = self._receipt_for("reviewer")
            self.assertEqual(after["pendingArchiveAgentId"], retry_b)
            self.assertTrue(after["hostAgentExists"])
            applied = LeafAgentArchive(self.config).archive(
                self._leaf_contract(workspace), dry_run=False
            )
            self.assertEqual((applied["leftAlone"], applied["owed"]), ([], []), applied)
            self.assertIsNotNone(self.runtime.agents[retry_b]["archivedAt"])

    def test_r1_moved_closed_and_reset_delivery_edges(self) -> None:
        from agents_remember.cli import role_held_reconcile  # noqa: PLC0415

        with self.subTest("R1-04: non-stubbed drain_moved_retry catches HeldSeatClosed"):
            _manager, old_id, path, _workspace = self._reserve_leaf()
            stale = self._receipt_for("reviewer")
            new_id = str(uuid.uuid4())
            moved = {
                **stale,
                "agentId": new_id,
                "status": "running",
                "bindingConfirmation": {"retried": True, "archivedAgentIds": [old_id]},
            }
            _write_receipt(path, moved)
            orig_recover = role_held_reconcile.recover_held_store_migration

            def close_then_recover(ref: Any, **kwargs: Any) -> Any:
                closed = {**moved, "status": "rejected", "agentId": str(uuid.uuid4())}
                _write_receipt(path, closed)
                return orig_recover(ref, **kwargs)

            with patch.object(
                role_held_reconcile, "recover_held_store_migration", side_effect=close_then_recover
            ):
                out = drain_held(self.config, path, stale)
            self.assertEqual(out["outcome"], "recipient-archived")

    def test_r1_reset_delivery_complete_false_single_read_enroll_and_catch(self) -> None:
        from agents_remember.controlplane.held_reset_index import ResetTarget  # noqa: PLC0415

        with self.subTest(
            "R1-09: held_reset_delivery complete=False, single-read, enroll, try/except"
        ):
            self.setUp()
            manager, old_id, path, workspace = self._reserve_leaf()
            new_id = str(uuid.uuid4())
            due_at = datetime.now(UTC) - timedelta(seconds=5)
            later = datetime.now(UTC) + timedelta(minutes=10)
            index = HeldResetIndex(self.config.coordination_root)
            index.schedule(ResetTarget(old_id, path, workspace, due_at))
            receipt = self._receipt_for("reviewer")
            receipt["agentId"] = new_id
            receipt["status"] = "running"
            receipt["execution"] = {
                "kind": "paseo-agent",
                "serverId": "srv_1",
                "workspaceId": "wks_1",
                "agentId": new_id,
            }
            path.write_text(json.dumps(receipt), encoding="utf-8")
            # Corrupt <new_id>.json -> complete=False -> gone=False (entry NOT dropped).
            store_path_for(workspace, new_id).parent.mkdir(parents=True, exist_ok=True)
            store_path_for(workspace, new_id).write_text("{broken", encoding="utf-8")
            entry = index.due_at(datetime.now(UTC))[0]
            res = drain_reset_entry(self.config, entry)
            self.assertFalse(res.gone)
            finish_reset_entry(index, entry, res, later)
            self.assertTrue(index.due_at(later + timedelta(seconds=1)))

            # Valid <new_id>.json with existing live successor: enroll preserves generation/backoff & single read.
            store_path_for(workspace, new_id).unlink()
            hold_message(
                workspace,
                new_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Limited.",
                    reason="provider-limit",
                    limited_until=due_at.isoformat(),
                ),
            )
            index.schedule(ResetTarget(new_id, path, workspace, later))
            live_entry = next(
                e for e in index.due_at(later + timedelta(seconds=1)) if e.target.agent_id == new_id
            )
            reads = 0
            orig_read = held_reset_delivery.read_waiting_rows

            def count_read(*args: Any, **kwargs: Any) -> Any:
                nonlocal reads
                reads += 1
                return orig_read(*args, **kwargs)

            with patch.object(held_reset_delivery, "read_waiting_rows", side_effect=count_read):
                pending, rekey = held_reset_delivery._inspect_reset_pending(entry.target)
            self.assertEqual((pending, reads), (False, 1))
            assert rekey is not None
            finish_reset_entry(
                index, entry, held_reset_delivery.ResetAttempt(attempted=False, gone=False), later
            )
            after_live = next(
                e for e in index.due_at(later + timedelta(seconds=1)) if e.target.agent_id == new_id
            )
            self.assertEqual(after_live.generation, live_entry.generation)
            self.assertEqual(after_live.target.reset_at, live_entry.target.reset_at)

            # Exception inside _rekey_or_retire_moved is caught by drain_reset_entry.
            with patch.object(
                held_reset_delivery, "_rekey_or_retire_moved", side_effect=OSError("disk")
            ):
                caught = drain_reset_entry(self.config, entry)
            self.assertEqual((caught.attempted, caught.gone), (False, False))

    def test_r1_multipart_recipient_gone_and_same_id_survivor_counts(self) -> None:
        from agents_remember.cli import role_held_answers  # noqa: PLC0415
        from agents_remember.models.role_agents import RoleMessageCall  # noqa: PLC0415

        with self.subTest("R1-11: real multi-part _deliver_waiting -> _recipient_gone (if ended:)"):
            self.setUp()
            manager, old_id, path, workspace = self._reserve_leaf()
            receipt = self._receipt_for("reviewer")
            receipt["status"] = "running"
            receipt["hostAgentExists"] = True
            _write_receipt(path, receipt)
            self.runtime.agents[old_id] = {
                "id": old_id,
                "agentId": old_id,
                "status": "idle",
                "lastTurn": {"state": "replied", "text": "ok"},
                "received": [],
                "archivedAt": None,
            }
            m1 = hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Part 1.",
                    reason="host-unreachable",
                    attempted_message_id="msg-part-1",
                ),
            )
            m2 = hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Part 2.",
                    reason="recipient-in-turn",
                ),
            )
            send_count = 0

            def multi_part_send(_batch: Any, _piece: list[dict[str, Any]]) -> dict[str, Any]:
                nonlocal send_count
                send_count += 1
                if send_count == 1:
                    return {"delivered": True, "taken": "started", "turnId": "t1"}
                return {"delivered": False, "refused": "archived"}

            with patch.object(role_held_messages, "_send_part", side_effect=multi_part_send):
                out = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual((out["outcome"], out["appliedToReceipt"]), ("recipient-gone", True))
            closed = self._receipt_for("reviewer")
            by_id = {row["messageId"]: row["how"] for row in closed["heldMessageLines"]}
            self.assertEqual(by_id[m1["heldMessageId"]], "delivered")
            self.assertIn(
                by_id[m2["heldMessageId"]],
                {"not-delivered-archived-or-gone", "closed-with-delivery-unconfirmed"},
            )
            self.assertEqual(
                [row["id"] for row in closed["heldStoreClosures"]["0"]["waitingMessages"]],
                [m2["heldMessageId"]],
            )
            self.assertFalse(store_path_for(workspace, old_id).exists())

        with self.subTest(
            "R1-12: same-ID still-held survivor normalizes reason & refreshes counts"
        ):
            self.setUp()
            manager, old_id, path, workspace = self._reserve_leaf()
            s1 = hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Survivor S1.",
                    reason="held-seat-unopened",
                ),
            )
            receipt = self._receipt_for("reviewer")
            receipt["status"] = "running"
            _write_receipt(path, receipt)
            from agents_remember.cli.paseo_launch import StartingAgent  # noqa: PLC0415

            send_ctx = role_held_answers._MessageSend(
                config=self.config,
                call=RoleMessageCall(role="reviewer", text="Survivor S1."),
                sender=StartingAgent(
                    role="manager",
                    identity="261112-BUG",
                    subject="261112-BUG",
                    agent_id=manager.agent_id,
                ),
                recipient=SimpleNamespace(agent_id=old_id),  # type: ignore[arg-type]
                located=(path, receipt, str(workspace)),
                withdrawn=None,
                collection=None,
            )
            stale_taken = {
                "heldMessageId": s1["heldMessageId"],
                "waitingMine": 2,
                "waitingTotal": 3,
            }
            ans = role_held_answers.answer_post_drain_hold(
                send_ctx,
                stale_taken,
                {"outcome": "still-held", "detail": "busy"},
                held_seat_ref(path, receipt),
                reason="held-seat-unopened",
                permission=None,
                detail="busy",
            )
            self.assertEqual(ans["heldReason"], "recipient-in-turn")
            self.assertEqual((ans["waitingMine"], ans["waitingTotal"]), (1, 1))
            dev_ans = developer_delivery._held_answer(
                stale_taken,
                {"outcome": "still-held", "detail": "busy"},
                reason="held-seat-unopened",
                detail="busy",
                original_agent_id=old_id,
                live_id=old_id,
                limited_until=None,
                receipt_status="running",
            )
            self.assertEqual(dev_ans["reason"], "recipient-in-turn")


if __name__ == "__main__":
    unittest.main()
