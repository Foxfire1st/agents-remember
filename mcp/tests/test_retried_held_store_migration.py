"""Hermetic tests for retried held-seat store migration, crash recovery, and archive safety."""

from __future__ import annotations

import json
import unittest
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agents_remember.cli import (
    role_held_migration,
    role_launch_confirmation,
)
from agents_remember.cli.paseo_role_tools import send_role_message, start_leaf_set
from agents_remember.cli.role_held_messages import (
    deliver_ended_turns,
    drain_held,
    sweep_held_messages,
    withdraw_message,
)
from agents_remember.cli.role_held_migration import (
    commit_held_seat_opening,
    commit_retried_launch_migration,
    record_pending_retry_agent,
    recover_held_store_migration,
)
from agents_remember.cli.role_held_store import (
    MIGRATION,
    PENDING_RETRY_AGENT_ID,
    held_seat_ref,
    open_held_store,
    settle_held_store,
)
from agents_remember.cli.role_launch_archive import (
    ArchiveAttempt,
    LeafAgentArchive,
    empty_archive_report,
    refuse_retired_start,
)
from agents_remember.cli.role_launch_receipts import _read_receipt, _receipt_path, _write_receipt
from agents_remember.cli.shared_held_store_reconciliation import reconcile_shared_held_stores
from agents_remember.controlplane.held_store_layout import (
    HeldMessage,
    held_queue_receipts,
    hold_message,
    store_path_for,
)
from agents_remember.errors import AuthorityError
from agents_remember.models.role_agents import RoleMessageCall, RoleStartSetCall
from agents_remember.models.role_launch import LaunchOutcome
from agents_remember.models.role_launcher import RoleSelection
from paseo_role_tools_test_support import RoleToolsTestCase, binding, selection_of
from test_paseo_launch import ROLE_REFS


def _workspace_path(receipt: dict[str, Any]) -> Path:
    workspace = receipt.get("workspace")
    if isinstance(workspace, dict):
        return Path(str(workspace["path"]))
    return Path(str(workspace))


class RetriedHeldStoreMigrationTests(RoleToolsTestCase):
    """End-to-end opening retry, crash cuts 1-4, archive boundary, and symlink fail-closed checks."""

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

    def _archive_leaf(self, workspace: Path, *, dry_run: bool) -> dict[str, Any]:
        return LeafAgentArchive(self.config).archive(
            self._leaf_contract(workspace),
            dry_run=dry_run,
        )

    def test_retried_open_no_concurrent_arrival_unlinks_old_and_cleans_up(self) -> None:
        manager, old_id, _path, workspace = self._reserve_leaf()
        creates = 0

        def fail_first_create(command: str, _payload: dict[str, Any]) -> None:
            nonlocal creates
            if command == "agent-create":
                creates += 1
                self.runtime.write_server_bindings = creates > 1

        self.runtime.observer = fail_first_create
        opened = self.message(manager, agent_id=old_id, text="Begin review.")
        self.assertEqual(
            (opened["ok"], opened["status"], opened["openedHeldSeat"]), (True, "accepted", True)
        )
        new_id = opened["recipientAgentId"]
        self.assertNotEqual(new_id, old_id)
        self.assertIs(opened["bindingConfirmation"]["retried"], True)
        self.assertFalse(store_path_for(workspace, old_id).exists())
        self.assertFalse(store_path_for(workspace, new_id).exists())

        receipt = self._receipt_for("reviewer")
        self.assertEqual(receipt["agentId"], new_id)
        self.assertEqual(receipt["heldWaiting"], 0)
        self.assertNotIn(MIGRATION, receipt)
        self.assertNotIn(PENDING_RETRY_AGENT_ID, receipt)

        preview = self._archive_leaf(workspace, dry_run=True)
        self.assertEqual(preview["leftAlone"], [], preview)
        applied = self._archive_leaf(workspace, dry_run=False)
        self.assertEqual((applied["leftAlone"], applied["owed"]), ([], []), applied)
        closed = self._receipt_for("reviewer")
        outcomes = closed["leafArchive"]["outcomes"]
        self.assertNotIn(old_id, outcomes)
        self.assertLessEqual(len(outcomes), 2)

    def test_retried_open_concurrent_arrival_preserves_fields_fifo_queue_and_cleanup(self) -> None:
        manager, old_id, path, workspace = self._reserve_leaf()
        creates = 0
        limited_until = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
        injected_ids: list[str] = []

        def retry_with_concurrent_arrivals(command: str, _payload: dict[str, Any]) -> None:
            nonlocal creates
            if command != "agent-create":
                return
            creates += 1
            self.runtime.write_server_bindings = creates > 1
            if creates == 2:
                first = hold_message(
                    workspace,
                    old_id,
                    HeldMessage(
                        sender_line="From manager",
                        sender_agent_id=manager.agent_id,
                        text="Second message with metadata.",
                        reason="held-seat-unopened",
                        permission="bash",
                        attempted_message_id="attempt-123",
                        limited_until=limited_until,
                    ),
                )
                second = hold_message(
                    workspace,
                    old_id,
                    HeldMessage(
                        sender_line="From manager",
                        sender_agent_id=manager.agent_id,
                        text="Third message plain.",
                        reason="held-seat-unopened",
                    ),
                )
                injected_ids.extend([first["heldMessageId"], second["heldMessageId"]])

        self.runtime.observer = retry_with_concurrent_arrivals
        opened = self.message(manager, agent_id=old_id, text="Opening message.")
        self.assertEqual(
            (opened["ok"], opened["status"], opened["openedHeldSeat"]), (True, "accepted", True)
        )
        new_id = opened["recipientAgentId"]
        self.assertNotEqual(new_id, old_id)
        self.assertFalse(store_path_for(workspace, old_id).exists())
        new_store_path = store_path_for(workspace, new_id)
        self.assertTrue(new_store_path.is_file())

        migrated = json.loads(new_store_path.read_text(encoding="utf-8"))
        rows = migrated["messages"]
        self.assertEqual([row["id"] for row in rows], injected_ids)
        self.assertEqual(
            [row["text"] for row in rows],
            ["Second message with metadata.", "Third message plain."],
        )
        self.assertEqual(
            [row["reason"] for row in rows], ["recipient-in-turn", "recipient-in-turn"]
        )
        self.assertEqual(rows[0]["permission"], "bash")
        self.assertEqual(rows[0]["attemptedMessageId"], "attempt-123")
        self.assertEqual(rows[0]["limitedUntil"], limited_until)

        receipt = self._receipt_for("reviewer")
        self.assertEqual(receipt["agentId"], new_id)
        self.assertEqual(receipt["heldWaiting"], 2)
        self.assertIn(path, held_queue_receipts(self.config))

        # While the live seat is in turn, a sweep keeps the receipt queued.
        self.runtime.agents[new_id]["status"] = "running"
        swept = sweep_held_messages(self.config)
        self.assertEqual(swept["stillHeld"], 1)
        self.assertIn(path, held_queue_receipts(self.config))

        # Once the turn ends, turn-end wake delivers row 1 (alone because of attemptedMessageId)
        # and the next turn-end wake delivers row 2 in exact FIFO order.
        self.runtime.agents[new_id]["status"] = "idle"
        woken_first = deliver_ended_turns(self.config, [new_id])
        self.assertEqual(woken_first["stillHeld"], 1)
        self.runtime.agents[new_id]["status"] = "idle"
        woken_second = deliver_ended_turns(self.config, [new_id])
        self.assertEqual(woken_second["delivered"], 1)
        delivered_texts = "\n".join(self.received(new_id))
        self.assertLess(
            delivered_texts.index("Second message with metadata."),
            delivered_texts.index("Third message plain."),
        )
        self.assertEqual(self._receipt_for("reviewer")["heldWaiting"], 0)
        applied = self._archive_leaf(workspace, dry_run=False)
        self.assertEqual((applied["leftAlone"], applied["owed"]), ([], []), applied)

    def test_racing_second_drain_during_open_claims_nothing_and_creates_no_second_agent(
        self,
    ) -> None:
        manager, old_id, path, workspace = self._reserve_leaf()
        raced: list[dict[str, Any]] = []
        triggered = False

        def race_during_open(command: str, _payload: dict[str, Any]) -> None:
            nonlocal triggered
            if command != "agent-create" or triggered:
                return
            triggered = True
            hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Arrived during open.",
                    reason="held-seat-unopened",
                ),
            )
            raced.append(drain_held(self.config, path, self._receipt_for("reviewer")))
            raced.append(sweep_held_messages(self.config))

        creates_before = len(self.runtime.calls)
        self.runtime.observer = race_during_open
        opened = self.message(manager, agent_id=old_id, text="First message.")
        self.assertEqual(opened["status"], "accepted")
        new_creates = [
            call[1]["agentId"]
            for call in self.runtime.calls[creates_before:]
            if call[0] == "agent-create"
        ]
        # Only one seat (old_id) is created (create_unopened + open_confirmed); zero second agent.
        self.assertEqual(set(new_creates), {old_id}, new_creates)
        self.assertEqual(raced[0]["outcome"], "still-held")
        self.assertEqual(raced[1]["delivered"], 0)
        self.assertEqual(self._receipt_for("reviewer")["heldWaiting"], 1)

    def _seed_same_id_crash(self) -> tuple[str, Path, Path, dict[str, Any], dict[str, Any]]:
        manager, old_id, path, workspace = self._reserve_leaf()
        self.runtime.agents[old_id] = {
            "id": old_id,
            "agentId": old_id,
            "status": "idle",
            "received": [],
            "archivedAt": None,
        }
        delivered = hold_message(
            workspace,
            old_id,
            HeldMessage(
                sender_line="From manager",
                sender_agent_id=manager.agent_id,
                text="Opening prompt message M1.",
                reason="held-seat-unopened",
            ),
        )
        survivor = hold_message(
            workspace,
            old_id,
            HeldMessage(
                sender_line="From manager",
                sender_agent_id=manager.agent_id,
                text="Survivor message S1.",
                reason="held-seat-unopened",
            ),
        )
        store_path = store_path_for(workspace, old_id)
        store = json.loads(store_path.read_text(encoding="utf-8"))
        claim = str(uuid.uuid4())
        store["deliveryClaim"] = claim
        store["deliveryClaimAt"] = "2020-01-01T00:00:00+00:00"
        store["deliveryClaimIds"] = [delivered["heldMessageId"]]
        store_path.write_text(json.dumps(store), encoding="utf-8")

        receipt = self._receipt_for("reviewer")
        ref = held_seat_ref(path, receipt)
        outcome = LaunchOutcome(
            kind="created",
            execution={"agentId": old_id, "status": "running"},
            applied={"id": "codex"},
        )
        with (
            patch.object(
                role_held_migration,
                "_write_store_file",
                side_effect=OSError("simulated crash after receipt before prune"),
            ),
            self.assertRaises(OSError),
        ):
            commit_held_seat_opening(
                ref,
                claim=claim,
                delivered_ids={delivered["heldMessageId"]},
                outcome=outcome,
            )
        return old_id, path, workspace, delivered, survivor

    def test_crash_cut_1_receipt_first_same_id_prune_avoids_double_open_resend_and_closure_misclassification(
        self,
    ) -> None:
        with self.subTest(
            "sweep/drain after crash recovers prune, never double-opens or resends M1"
        ):
            old_id, path, workspace, delivered, survivor = self._seed_same_id_crash()
            after_crash = self._receipt_for("reviewer")
            self.assertEqual(after_crash["status"], "running")
            self.assertIn("openedHeldAt", after_crash)
            self.assertTrue(after_crash.get("hostAgentExists"))
            self.assertNotIn("archivedAgentIds", after_crash.get("bindingConfirmation") or {})
            self.assertEqual(after_crash[MIGRATION]["from"], old_id)
            self.assertEqual(after_crash[MIGRATION]["to"], old_id)
            self.assertEqual(after_crash[MIGRATION]["deliveredIds"], [delivered["heldMessageId"]])

            creates = 0

            def count_creates(command: str, _payload: dict[str, Any]) -> None:
                nonlocal creates
                if command == "agent-create":
                    creates += 1

            self.runtime.observer = count_creates
            result = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual(creates, 0)
            self.assertEqual(result["outcome"], "delivered")
            self.assertEqual(result["endedIds"], [survivor["heldMessageId"]])
            sent = "\n".join(self.received(old_id))
            self.assertIn("Survivor message S1.", sent)
            self.assertNotIn("Opening prompt message M1.", sent)
            self.assertNotIn(MIGRATION, self._receipt_for("reviewer"))
            self.assertNotIn(
                "deliveryClaim",
                json.loads(store_path_for(workspace, old_id).read_text(encoding="utf-8")),
            )

        with self.subTest("closure after crash records only survivor S1 and preserves M1 line"):
            self.setUp()
            _old_id, path, _workspace, delivered, survivor = self._seed_same_id_crash()
            ref = held_seat_ref(path, self._receipt_for("reviewer"))
            settlement = settle_held_store(ref, host_state="archived")
            self.assertEqual(settlement.message_count, 1)
            closed = self._receipt_for("reviewer")
            closure = closed["heldStoreClosures"][str(ref.generation)]
            self.assertEqual(
                [row["id"] for row in closure["waitingMessages"]], [survivor["heldMessageId"]]
            )
            self.assertIn(
                delivered["heldMessageId"],
                {row["messageId"] for row in closed.get("heldMessageLines", [])},
            )

    def test_crash_cut_2_pre_receipt_retry_pending_retry_agent_reconciled_by_archive(self) -> None:
        _manager, _old_id, path, workspace = self._reserve_leaf()
        receipt = self._receipt_for("reviewer")
        ref = held_seat_ref(path, receipt)
        retry_id = str(uuid.uuid4())
        self.runtime.agents[retry_id] = {
            "id": retry_id,
            "agentId": retry_id,
            "status": "running",
            "received": [],
            "archivedAt": None,
        }
        record_pending_retry_agent(ref, retry_id, claim="claim-1")

        updated = self._receipt_for("reviewer")
        self.assertEqual(updated[PENDING_RETRY_AGENT_ID], retry_id)
        attempt = ArchiveAttempt(
            self.config,
            self._leaf_contract(workspace),
            {"repository": "agents-remember", "path": "master/01_leaf.json"},
            10_000.0,
            empty_archive_report(),
        )
        recorded = attempt._recorded_targets(path, updated)
        assert recorded is not None
        targets, _outcomes = recorded
        self.assertIn(retry_id, targets)
        self.assertLessEqual(len(targets), 2)

        preview = self._archive_leaf(workspace, dry_run=True)
        self.assertEqual(preview["leftAlone"], [], preview)
        self.assertIn(retry_id, {row["agentId"] for row in preview["owed"]})
        applied = self._archive_leaf(workspace, dry_run=False)
        self.assertEqual((applied["leftAlone"], applied["owed"]), ([], []), applied)
        self.assertIsNotNone(self.runtime.agents[retry_id]["archivedAt"])

        # refuse_retired_start also cleans up a pending retry agent.
        refused_id = str(uuid.uuid4())
        self.runtime.agents[refused_id] = {
            "id": refused_id,
            "agentId": refused_id,
            "status": "running",
            "received": [],
            "archivedAt": None,
        }
        fresh = self._receipt_for("reviewer")
        fresh[PENDING_RETRY_AGENT_ID] = refused_id
        _write_receipt(path, fresh)
        refuse_retired_start(
            self.config,
            path,
            self._receipt_for("reviewer"),
            creation_returned=True,
        )
        self.assertIsNotNone(self.runtime.agents[refused_id]["archivedAt"])
        after_refuse = self._receipt_for("reviewer")
        self.assertLessEqual(len(after_refuse["leafArchive"]["outcomes"]), 2)
        self.assertNotIn(PENDING_RETRY_AGENT_ID, after_refuse)
        rearchived = self._archive_leaf(workspace, dry_run=False)
        self.assertEqual((rearchived["leftAlone"], rearchived["owed"]), ([], []), rearchived)

    def _seed_pending_copy_cut(
        self,
        *,
        with_new_store_already: bool = False,
        phase: str = "pending-copy",
    ) -> tuple[Any, str, str, Path, Path, str, str]:
        manager, old_id, path, workspace = self._reserve_leaf()
        new_id = str(uuid.uuid4())
        self.runtime.agents[new_id] = {
            "id": new_id,
            "agentId": new_id,
            "status": "idle",
            "received": [],
            "archivedAt": None,
        }
        delivered = hold_message(
            workspace,
            old_id,
            HeldMessage(
                sender_line="From manager",
                sender_agent_id=manager.agent_id,
                text="Already delivered on open.",
                reason="held-seat-unopened",
            ),
        )
        survivor = hold_message(
            workspace,
            old_id,
            HeldMessage(
                sender_line="From manager",
                sender_agent_id=manager.agent_id,
                text="Earlier survivor S1.",
                reason="held-seat-unopened",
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
            "claim": "claim-cut",
            "survivorIds": [survivor["heldMessageId"]],
            "deliveredIds": [delivered["heldMessageId"]],
            "resetRekeyPending": False,
            "phase": phase,
        }
        path.write_text(json.dumps(receipt), encoding="utf-8")
        if with_new_store_already:
            old_store = json.loads(store_path_for(workspace, old_id).read_text(encoding="utf-8"))
            survivor_row = next(
                row for row in old_store["messages"] if row["id"] == survivor["heldMessageId"]
            )
            store_path_for(workspace, new_id).write_text(
                json.dumps(
                    {
                        "schema": old_store["schema"],
                        "agentId": new_id,
                        "messages": [{**survivor_row, "reason": "recipient-in-turn"}],
                    }
                ),
                encoding="utf-8",
            )
        return (
            manager,
            old_id,
            new_id,
            path,
            workspace,
            delivered["heldMessageId"],
            survivor["heldMessageId"],
        )

    def test_crash_cut_3_after_receipt_before_copy_resumes_ahead_of_admission_withdrawal_and_drain(
        self,
    ) -> None:
        with self.subTest("admission resumes copy first so new arrival never overtakes S1"):
            manager, old_id, new_id, path, workspace, _d1, s1 = self._seed_pending_copy_cut()
            self.runtime.agents[new_id]["status"] = "running"
            answer = send_role_message(
                self.config,
                RoleMessageCall(agent_id=new_id, text="Later arrival S2."),
                environment=manager.environment(),
            )
            self.assertEqual(answer["status"], "held")
            self.assertFalse(store_path_for(workspace, old_id).exists())
            rows = json.loads(store_path_for(workspace, new_id).read_text(encoding="utf-8"))[
                "messages"
            ]
            self.assertEqual(rows[0]["id"], s1)
            self.assertEqual(
                [row["text"] for row in rows], ["Earlier survivor S1.", "Later arrival S2."]
            )
            self.assertNotIn(MIGRATION, self._receipt_for("reviewer"))

        with self.subTest("withdrawal resumes copy first and withdraws S1"):
            self.setUp()
            manager, old_id, new_id, path, workspace, _d1, s1 = self._seed_pending_copy_cut()
            receipt = self._receipt_for("reviewer")
            ref = held_seat_ref(path, receipt)
            with open_held_store(ref):
                withdrawn = withdraw_message(workspace, new_id, s1, manager.agent_id)
            assert withdrawn is not None
            self.assertEqual(withdrawn["id"], s1)
            self.assertFalse(store_path_for(workspace, old_id).exists())
            self.assertEqual(
                json.loads(store_path_for(workspace, new_id).read_text(encoding="utf-8"))[
                    "messages"
                ],
                [],
            )

        with self.subTest("drain resumes copy first and delivers S1 to new_id"):
            self.setUp()
            _manager, old_id, new_id, path, workspace, _d1, s1 = self._seed_pending_copy_cut()
            result = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual(result["outcome"], "delivered")
            self.assertEqual(result["endedIds"], [s1])
            self.assertFalse(store_path_for(workspace, old_id).exists())
            self.assertIn("Earlier survivor S1.", "\n".join(self.received(new_id)))

    def test_crash_cut_4_after_copy_before_unlink_archive_preview_shared_reconcile_and_fail_closed(
        self,
    ) -> None:
        with self.subTest("non-mutating preview and clean archive settlement"):
            _manager, old_id, new_id, path, workspace, d1, s1 = self._seed_pending_copy_cut(
                with_new_store_already=True
            )
            before_receipt = path.read_text(encoding="utf-8")
            preview = self._archive_leaf(workspace, dry_run=True)
            self.assertEqual(preview["leftAlone"], [], preview)
            self.assertTrue(store_path_for(workspace, old_id).is_file())
            self.assertEqual(path.read_text(encoding="utf-8"), before_receipt)

            applied = self._archive_leaf(workspace, dry_run=False)
            self.assertEqual((applied["leftAlone"], applied["owed"]), ([], []), applied)
            self.assertFalse(store_path_for(workspace, old_id).exists())
            self.assertFalse(store_path_for(workspace, new_id).exists())
            closed = self._receipt_for("reviewer")
            waiting = closed["heldStoreClosures"]["0"]["waitingMessages"]
            self.assertEqual([row["id"] for row in waiting], [s1])
            self.assertNotIn(d1, {row["id"] for row in waiting})

        with self.subTest(
            "shared_held_store_reconciliation recovers migration without closing live seat"
        ):
            self.setUp()
            _manager, old_id, new_id, path, workspace, _d1, s1 = self._seed_pending_copy_cut(
                with_new_store_already=True
            )
            # Shared reconciliation inspects config.workspace_root.
            shared_config = replace(self.config, workspace_root=workspace)
            preview = reconcile_shared_held_stores(shared_config, dry_run=True, servers=[])
            self.assertEqual(preview["state"], "previewed")
            self.assertTrue(store_path_for(workspace, old_id).is_file())

            reconciled = reconcile_shared_held_stores(shared_config, dry_run=False, servers=[])
            self.assertEqual(reconciled["state"], "reconciled")
            self.assertFalse(store_path_for(workspace, old_id).exists())
            self.assertTrue(store_path_for(workspace, new_id).is_file())
            self.assertNotIn("retiredBy", self._receipt_for("reviewer"))
            rows = json.loads(store_path_for(workspace, new_id).read_text(encoding="utf-8"))[
                "messages"
            ]
            self.assertEqual([row["id"] for row in rows], [s1])

        with self.subTest("truly unowned store still fails closed at _check_unowned_stores"):
            self.setUp()
            _manager, _old_id, _new_id, _path, workspace, _d1, _s1 = self._seed_pending_copy_cut()
            stranger_id = str(uuid.uuid4())
            hold_message(
                workspace,
                stranger_id,
                HeldMessage(
                    sender_line="From stranger",
                    sender_agent_id=str(uuid.uuid4()),
                    text="Unowned orphan.",
                    reason="recipient-in-turn",
                ),
            )
            preview = self._archive_leaf(workspace, dry_run=True)
            self.assertTrue(
                any(stranger_id in str(blocker) for blocker in preview["leftAlone"]),
                preview["leftAlone"],
            )

        with self.subTest("conflicting same-ID payload fails closed"):
            self.setUp()
            _manager, old_id, new_id, path, workspace, _d1, s1 = self._seed_pending_copy_cut(
                with_new_store_already=True
            )
            new_store = json.loads(store_path_for(workspace, new_id).read_text(encoding="utf-8"))
            new_store["messages"][0]["text"] = "TAMPERED CONFLICTING TEXT"
            store_path_for(workspace, new_id).write_text(json.dumps(new_store), encoding="utf-8")
            with self.assertRaises(ValueError):
                recover_held_store_migration(
                    held_seat_ref(path, self._receipt_for("reviewer")), config=self.config
                )

    def test_symlink_and_non_regular_file_refusal_on_old_and_new_stores(self) -> None:
        _manager, old_id, new_id, path, workspace, _d1, _s1 = self._seed_pending_copy_cut()
        decoy = self.root / "decoy.json"
        decoy.write_text('{"agentId": "decoy", "messages": []}', encoding="utf-8")

        with self.subTest("symlink on new store fails closed"):
            new_path = store_path_for(workspace, new_id)
            new_path.symlink_to(decoy)
            with self.assertRaises((ValueError, AuthorityError)):
                recover_held_store_migration(
                    held_seat_ref(path, self._receipt_for("reviewer")), config=self.config
                )
            new_path.unlink()

        with self.subTest("directory at new store fails closed"):
            new_path = store_path_for(workspace, new_id)
            new_path.mkdir()
            with self.assertRaises((ValueError, AuthorityError)):
                recover_held_store_migration(
                    held_seat_ref(path, self._receipt_for("reviewer")), config=self.config
                )
            new_path.rmdir()

        with self.subTest("symlink on old store fails closed"):
            old_path = store_path_for(workspace, old_id)
            old_path.unlink()
            old_path.symlink_to(decoy)
            with self.assertRaises((ValueError, AuthorityError)):
                recover_held_store_migration(
                    held_seat_ref(path, self._receipt_for("reviewer")), config=self.config
                )
            old_path.unlink()

        with self.subTest("commit_retried_launch_migration refuses symlink new store"):
            self.setUp()
            _m, old_id, path, workspace = self._reserve_leaf()
            receipt = self._receipt_for("reviewer")
            old_ref = held_seat_ref(path, receipt)
            new_id = str(uuid.uuid4())
            hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=str(uuid.uuid4()),
                    text="Waiting on start.",
                    reason="start-unfinished",
                ),
            )
            store_path_for(workspace, new_id).symlink_to(decoy)
            next_receipt = {**receipt, "status": "running", "agentId": new_id}
            with self.assertRaises((ValueError, AuthorityError)):
                commit_retried_launch_migration(old_ref, next_receipt)

    def test_r1_open_refusal_and_archive_cap(self) -> None:
        from agents_remember.cli import (  # noqa: PLC0415
            role_held_opening,
            role_launch_outcome,
        )
        from agents_remember.kernel.file_lock import exclusive_file_lock  # noqa: PLC0415
        from agents_remember.models.role_launch import LaunchOutcome  # noqa: PLC0415

        with self.subTest(
            "R1-03: non-lost BRIDGE_REFUSED after retry preserves fence and adopts B"
        ):
            self.setUp()
            manager, old_id, path, workspace = self._reserve_leaf()
            retry_b = str(uuid.uuid4())
            hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Open message.",
                    reason="held-seat-unopened",
                ),
            )
            receipt = self._receipt_for("reviewer")
            req_id = str(receipt["requestId"])
            self.runtime.agents[old_id] = {
                "id": old_id,
                "agentId": old_id,
                "status": "closed",
                "archivedAt": "2026-10-02T00:00:00.000Z",
            }
            self.runtime.agents[retry_b] = {
                "id": retry_b,
                "agentId": retry_b,
                "status": "running",
                "timeline": [f"ar-role-launch:{req_id}:retry-1:first-message"],
                "received": [],
                "archivedAt": None,
            }

            def refused_after_retry(_cfg: Any, _call: Any, **kwargs: Any) -> LaunchOutcome:
                kwargs["guard"]()
                kwargs["execution"].on_retry_agent(retry_b)
                return LaunchOutcome(kind="refused", code="paseo_bridge_refused", message="refused")

            with patch.object(
                role_held_opening, "run_confirmed_launch", side_effect=refused_after_retry
            ):
                first = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual(first["outcome"], "open-failed")
            after_first = self._receipt_for("reviewer")
            self.assertTrue(after_first.get("heldOpenPending"))
            self.assertEqual(after_first.get(PENDING_RETRY_AGENT_ID), retry_b)
            adopted = drain_held(self.config, path, after_first)
            self.assertEqual((adopted["outcome"], adopted["liveAgentId"]), ("opened", retry_b))

        with self.subTest("R1-05: refused predecessor + retry folds into <=2 archive ceiling"):
            self.setUp()
            _m, old_id, path, workspace = self._reserve_leaf()
            pred_id, retry_b = str(uuid.uuid4()), str(uuid.uuid4())
            for aid in (pred_id, retry_b):
                self.runtime.agents[aid] = {
                    "id": aid,
                    "agentId": aid,
                    "status": "running",
                    "received": [],
                    "archivedAt": None,
                }
            receipt = self._receipt_for("reviewer")
            receipt["status"] = "starting"
            receipt["pendingArchiveAgentId"] = pred_id
            receipt[PENDING_RETRY_AGENT_ID] = retry_b
            _write_receipt(path, receipt)
            with exclusive_file_lock(path, "role execution receipt"):
                resp = role_launch_outcome.publish_launch_outcome(
                    path,
                    self._receipt_for("reviewer"),
                    receipt["replayRequest"],
                    LaunchOutcome(kind="refused", code="paseo_bridge_refused", message="refused"),
                )
            self.assertEqual(resp.status_code, 502)
            after = self._receipt_for("reviewer")
            self.assertNotIn(PENDING_RETRY_AGENT_ID, after)
            self.assertEqual(after["pendingArchiveAgentId"], pred_id)
            self.assertEqual(after["agentId"], retry_b)
            applied = self._archive_leaf(workspace, dry_run=False)
            self.assertEqual((applied["leftAlone"], applied["owed"]), ([], []), applied)
            self.assertIsNotNone(self.runtime.agents[pred_id]["archivedAt"])
            self.assertIsNotNone(self.runtime.agents[retry_b]["archivedAt"])

    def test_r1_ordinary_retry_predecessor_and_pinned_first_message_format(self) -> None:
        from agents_remember.cli import (  # noqa: PLC0415
            paseo_launch,
            role_launch_confirmation,
            role_launch_receipts,
        )
        from agents_remember.models.host.port import host_port  # noqa: PLC0415

        with self.subTest(
            "R1-06 + R1-02: reconciled ordinary retry settles predecessor & owns_execution"
        ):
            self.setUp()
            manager, old_id, path, workspace = self._reserve_leaf()
            pred_req_id = str(uuid.uuid4())
            pred_agent_id = str(uuid.uuid4())
            retry_b = str(uuid.uuid4())
            history_dir = path.parent / "history"
            history_dir.mkdir(parents=True, exist_ok=True)
            pred_path = history_dir / f"{pred_req_id}.json"
            receipt = self._receipt_for("reviewer")
            pred_receipt = {
                **receipt,
                "requestId": pred_req_id,
                "agentId": pred_agent_id,
                "status": "running",
                "retireIntent": {
                    "caller": "manager",
                    "callerAgentId": manager.agent_id,
                    "reason": "replace",
                    "detail": "Replaced by successor launch.",
                    "replacementRequestId": str(receipt["requestId"]),
                    "at": "2026-10-02T00:00:00+00:00",
                },
            }
            pred_path.write_text(json.dumps(pred_receipt), encoding="utf-8")
            hold_message(
                workspace,
                pred_agent_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Waiting on predecessor.",
                    reason="recipient-in-turn",
                ),
            )
            receipt["status"] = "starting"
            receipt["heldSeat"] = False
            receipt["pendingArchiveAgentId"] = pred_agent_id
            receipt["predecessorReports"] = {"requestId": pred_req_id}
            receipt["replayRequest"] = {
                **receipt["replayRequest"],
                "archiveAgentId": pred_agent_id,
                "agent": {
                    **receipt["replayRequest"]["agent"],
                    "agentId": old_id,
                    "prompt": receipt["heldOpeningPrompt"],
                },
            }
            _write_receipt(path, receipt)
            record_pending_retry_agent(held_seat_ref(path, receipt), retry_b)
            req_id = str(receipt["requestId"])
            self.runtime.agents[retry_b] = {
                "id": retry_b,
                "agentId": retry_b,
                "provider": "claude",
                "status": "running",
                "timeline": [f"ar-role-launch:{req_id}:retry-1:first-message"],
                "received": [],
                "archivedAt": None,
            }
            resp = role_launch_receipts._execute_prepared_launch(
                self.config, path, self._receipt_for("reviewer")
            )
            self.assertEqual(resp.status_code, 200)
            updated = self._receipt_for("reviewer")
            self.assertTrue(host_port().owns_execution(updated["execution"]))
            self.assertTrue(updated["execution"].get("serverId"))
            self.assertTrue(updated["execution"].get("workspaceId"))
            self.assertTrue(updated["bindingConfirmation"]["retried"])
            self.assertNotIn("pendingArchiveAgentId", updated)
            settled_pred = json.loads(pred_path.read_text(encoding="utf-8"))
            self.assertNotIn("retireIntent", settled_pred)
            self.assertIn("retiredBy", settled_pred)
            self.assertFalse(store_path_for(workspace, pred_agent_id).exists())

        with self.subTest(
            "R1-07: opening_first_message_id pinned against paseo_bridge.mjs literals"
        ):
            bridge_src = (
                Path(paseo_launch.__file__).resolve().parent / "paseo_bridge.mjs"
            ).read_text(encoding="utf-8")
            self.assertIn("const FIRST_MESSAGE_SUFFIX = ':first-message'", bridge_src)
            self.assertIn("firstMessageId: `${idempotencyKey}${FIRST_MESSAGE_SUFFIX}`", bridge_src)
            req = "11111111-2222-3333-4444-555555555555"
            a_id, b_id = str(uuid.uuid4()), str(uuid.uuid4())
            self.assertEqual(
                paseo_launch.opening_first_message_id(req, a_id, a_id),
                f"ar-role-launch:{req}:first-message",
            )
            self.assertEqual(
                paseo_launch.opening_first_message_id(req, a_id, b_id),
                f"ar-role-launch:{req}:retry-1:first-message",
            )
            retry_call = role_launch_confirmation._retry_launch_call(
                {"agent": {"agentId": a_id, "idempotencyKey": f"ar-role-launch:{req}"}}, b_id
            )
            self.assertEqual(
                f"{retry_call['agent']['idempotencyKey']}{paseo_launch.FIRST_MESSAGE_SUFFIX}",
                f"ar-role-launch:{req}:retry-1:first-message",
            )
            self.assertEqual(
                paseo_launch.opening_first_message_id(
                    req, a_id, b_id, base_idempotency_key=f"ar-role-launch:{req}:retry-1"
                ),
                f"ar-role-launch:{req}:retry-1:open-retry-1:first-message",
            )

    def test_r1_strict_unopened_guard_and_dual_live_candidates(self) -> None:
        with self.subTest("R1-08: strict _is_cleanly_unopened & dual-live candidate checks"):
            from agents_remember.cli.role_held_reconcile import (  # noqa: PLC0415
                _is_cleanly_unopened,
            )
            from agents_remember.models.host.port import AgentReading  # noqa: PLC0415

            self.assertFalse(_is_cleanly_unopened(AgentReading(lifecycle="idle", last_turn=None)))
            self.assertTrue(_is_cleanly_unopened(AgentReading(lifecycle="idle", last_turn="none")))

            def seed_pair(
                state_b: dict[str, Any], state_a: dict[str, Any] | None = None
            ) -> tuple[str, str, Path, str]:
                self.setUp()
                manager, old_id, path, workspace = self._reserve_leaf()
                retry_b = str(uuid.uuid4())
                hold_message(
                    workspace,
                    old_id,
                    HeldMessage(
                        sender_line="From manager",
                        sender_agent_id=manager.agent_id,
                        text="Keep M1.",
                        reason="held-seat-unopened",
                    ),
                )
                receipt = self._receipt_for("reviewer")
                receipt["heldOpenPending"] = True
                receipt[PENDING_RETRY_AGENT_ID] = retry_b
                _write_receipt(path, receipt)
                self.runtime.agents[retry_b] = {
                    "id": retry_b,
                    "agentId": retry_b,
                    "archivedAt": None,
                    "received": [],
                    **state_b,
                }
                if state_a is not None:
                    self.runtime.agents[old_id] = {
                        "id": old_id,
                        "agentId": old_id,
                        "archivedAt": None,
                        **state_a,
                    }
                return old_id, retry_b, path, str(receipt["requestId"])

            unopened = {"status": "idle", "lastTurn": {"state": "none"}}
            for label, state in (
                ("pending_permission", {**unopened, "pendingPermissions": [{"toolName": "Bash"}]}),
                ("error", {**unopened, "lastError": "boom"}),
                ("attention", {**unopened, "attentionReason": "finished"}),
            ):
                with self.subTest(flag=label):
                    _old, retry_b, path, _req = seed_pair(state)
                    res = drain_held(self.config, path, self._receipt_for("reviewer"))
                    self.assertEqual(res["outcome"], "still-held")
                    self.assertIsNone(self.runtime.agents[retry_b]["archivedAt"])

            old_id, retry_b, path, req_id = seed_pair(unopened, {"status": "running"})
            self.runtime.agents[old_id]["timeline"] = [f"ar-role-launch:{req_id}:first-message"]
            res = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual((res["outcome"], res["liveAgentId"]), ("opened", old_id))
            self.assertIsNotNone(self.runtime.agents[retry_b]["archivedAt"])

            old_id, retry_b, path, _req = seed_pair(
                unopened, {"status": "idle", "lastTurn": {"state": "replied", "text": "work"}}
            )
            res = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual(res["outcome"], "still-held")
            self.assertIsNone(self.runtime.agents[retry_b]["archivedAt"])
            self.assertIsNone(self.runtime.agents[old_id]["archivedAt"])

    def test_r1_reconcile_source_sort_order_rekey_claims_and_closed_propagation(self) -> None:
        from dataclasses import replace  # noqa: PLC0415

        from agents_remember.cli import (  # noqa: PLC0415
            shared_held_store_reconciliation,
        )
        from agents_remember.cli.role_held_migration import (  # noqa: PLC0415
            reconcile_migration_source,
        )

        with self.subTest(
            "R1-10: closed reconcile_migration_source, new_id<old_id, claimIds, HeldSeatClosed"
        ):
            self.setUp()
            _m, old_id, new_id, path, workspace, _d1, s1 = self._seed_pending_copy_cut()
            receipt = self._receipt_for("reviewer")
            receipt["status"] = "rejected"
            _write_receipt(path, receipt)
            reconcile_migration_source(
                held_seat_ref(path, receipt), old_id, config=self.config, remove_lock=True
            )
            self.assertFalse(store_path_for(workspace, old_id).exists())
            self.assertFalse(store_path_for(workspace, new_id).exists())
            closed = self._receipt_for("reviewer")
            self.assertEqual(
                [row["id"] for row in closed["heldStoreClosures"]["0"]["waitingMessages"]], [s1]
            )

            # new_id < old_id lexicographic sort-order in shared reconciliation.
            self.setUp()
            manager, _orig, path, workspace = self._reserve_leaf()
            old_hi = "ffffffff-ffff-4fff-8fff-ffffffffffff"
            new_lo = "00000000-0000-4000-8000-000000000001"
            self.runtime.agents[new_lo] = {
                "id": new_lo,
                "agentId": new_lo,
                "status": "closed",
                "archivedAt": "2026-10-02T00:00:00.000Z",
            }
            row = hold_message(
                workspace,
                old_hi,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Order test.",
                    reason="recipient-in-turn",
                ),
            )
            store_path_for(workspace, new_lo).write_text(
                store_path_for(workspace, old_hi)
                .read_text(encoding="utf-8")
                .replace(old_hi, new_lo),
                encoding="utf-8",
            )
            receipt = self._receipt_for("reviewer")
            receipt["agentId"] = new_lo
            receipt["status"] = "rejected"
            receipt[MIGRATION] = {
                "from": old_hi,
                "to": new_lo,
                "generation": 0,
                "claim": None,
                "survivorIds": [row["heldMessageId"]],
                "deliveredIds": [],
                "resetRekeyPending": False,
                "phase": "pending-unlink",
            }
            path.write_text(json.dumps(receipt), encoding="utf-8")
            cfg_ws = replace(self.config, workspace_root=workspace)
            reconciled = shared_held_store_reconciliation.reconcile_shared_held_stores(
                cfg_ws, dry_run=False, servers=[]
            )
            self.assertEqual(reconciled["preserved"], 0, reconciled)
            self.assertFalse(store_path_for(workspace, old_hi).exists())
            self.assertFalse(store_path_for(workspace, new_lo).exists())

    def test_r1_rekey_claim_ids_and_held_seat_closed_propagation(self) -> None:
        from agents_remember.cli import role_launch_receipts  # noqa: PLC0415
        from agents_remember.cli.role_held_store import (  # noqa: PLC0415
            HeldSeatClosed,
            settle_held_store,
        )

        with self.subTest("R1-10: pending-reset-rekey closure preserves deliveryClaimIds"):
            self.setUp()
            manager, old_id, path, workspace = self._reserve_leaf()
            new_id = str(uuid.uuid4())
            held = hold_message(
                workspace,
                new_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Claimed during rekey.",
                    reason="recipient-in-turn",
                ),
            )
            new_store_path = store_path_for(workspace, new_id)
            new_store = json.loads(new_store_path.read_text(encoding="utf-8"))
            new_store["deliveryClaim"] = "claim-rekey"
            new_store["deliveryClaimIds"] = [held["heldMessageId"]]
            new_store_path.write_text(json.dumps(new_store), encoding="utf-8")
            receipt = self._receipt_for("reviewer")
            receipt["agentId"] = new_id
            receipt["status"] = "running"
            receipt[MIGRATION] = {
                "from": old_id,
                "to": new_id,
                "generation": 0,
                "claim": None,
                "survivorIds": [held["heldMessageId"]],
                "deliveredIds": [],
                "resetRekeyPending": True,
                "phase": "pending-reset-rekey",
            }
            path.write_text(json.dumps(receipt), encoding="utf-8")
            settle_held_store(held_seat_ref(path, receipt), host_state="archived")
            closed = self._receipt_for("reviewer")
            self.assertEqual(
                closed["heldStoreClosures"]["0"]["waitingMessages"][0]["how"],
                "closed-with-delivery-unconfirmed",
            )

            # HeldSeatClosed inside _execute_confirmed_launch is NOT swallowed.
            self.setUp()
            _m, old_id, path, _ws = self._reserve_leaf()
            receipt = self._receipt_for("reviewer")
            with (
                patch.object(
                    role_launch_receipts,
                    "run_confirmed_launch",
                    side_effect=HeldSeatClosed(old_id, "closed"),
                ),
                self.assertRaises(HeldSeatClosed),
            ):
                role_launch_receipts._execute_confirmed_launch(
                    self.config, path, receipt, receipt["replayRequest"]
                )


if __name__ == "__main__":
    unittest.main()
