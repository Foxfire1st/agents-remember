"""Hermetic tests for held-store migration durability, unresolved-open fence, archive, and caller guards."""

from __future__ import annotations

import json
import sqlite3
import unittest
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agents_remember.cli import (
    developer_delivery,
    paseo_role_tools,
    role_held_answers,
    role_held_migration,
    role_held_opening,
    role_held_reconcile,
    role_launch_confirmation,
    role_launch_receipts,
)
from agents_remember.cli.developer_delivery import DeveloperDelivery, deliver_or_hold
from agents_remember.cli.paseo_launch import opening_first_message_id
from agents_remember.cli.paseo_role_tools import send_role_message, start_leaf_set
from agents_remember.cli.role_held_messages import drain_held, sweep_held_messages
from agents_remember.cli.role_held_migration import (
    commit_held_seat_opening,
    finish_migration_copy_locked,
    finish_migration_post_work,
    preview_held_store_migration,
    record_pending_retry_agent,
    recover_held_store_migration,
)
from agents_remember.cli.role_held_reconcile import prepare_drain_seat
from agents_remember.cli.role_held_store import (
    MIGRATION,
    PENDING_RETRY_AGENT_ID,
    HeldSeatClosed,
    MigrationPostWork,
    held_seat_ref,
    settle_held_store,
)
from agents_remember.cli.role_launch_archive import LeafAgentArchive
from agents_remember.cli.role_launch_outcome import publish_launch_outcome
from agents_remember.cli.role_launch_receipts import (
    _read_receipt,
    _receipt_path,
    _run_prepared_launch,
    _write_receipt,
)
from agents_remember.cli.shared_held_store_reconciliation import reconcile_shared_held_stores
from agents_remember.controlplane.held_store_layout import (
    HeldMessage,
    held_queue_receipts,
    hold_message,
    store_path_for,
)
from agents_remember.errors import AuthorityError
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.models.host.port import host_port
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
    return Path(str(workspace["path"])) if isinstance(workspace, dict) else Path(str(workspace))


class RetriedHeldStoreRemediationTests(RoleToolsTestCase):
    """Durability, unresolved attempt-2 reconciliation, closed-seat safety, proof & caller guards."""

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
        workspace = _workspace_path(self._receipt_for("reviewer"))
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
            self._leaf_contract(workspace), dry_run=dry_run
        )

    def _seed_pending_copy(
        self, *, with_pending_line: bool = False, phase: str = "pending-copy"
    ) -> tuple[Any, str, str, Path, Path, str]:
        manager, old_id, path, workspace = self._reserve_leaf()
        new_id = str(uuid.uuid4())
        self.runtime.agents[new_id] = {
            "id": new_id,
            "agentId": new_id,
            "status": "idle",
            "received": [],
            "archivedAt": None,
        }
        survivor = hold_message(
            workspace,
            old_id,
            HeldMessage(
                sender_line="From manager",
                sender_agent_id=manager.agent_id,
                text="Survivor S1.",
                reason="held-seat-unopened",
            ),
        )
        if with_pending_line:
            old_path = store_path_for(workspace, old_id)
            store = json.loads(old_path.read_text(encoding="utf-8"))
            store["pendingLines"] = [
                {
                    "messageId": "staged-line-1",
                    "senderAgentId": manager.agent_id,
                    "ended": "delivered",
                    "at": datetime.now(UTC).isoformat(),
                }
            ]
            old_path.write_text(json.dumps(store), encoding="utf-8")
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
            "claim": "claim-proof",
            "survivorIds": [survivor["heldMessageId"]],
            "deliveredIds": [],
            "resetRekeyPending": False,
            "phase": phase,
        }
        path.write_text(json.dumps(receipt), encoding="utf-8")
        return manager, old_id, new_id, path, workspace, survivor["heldMessageId"]

    def test_write_before_unlink_preserves_pending_lines_on_crash(self) -> None:
        _manager, old_id, new_id, path, workspace, s1 = self._seed_pending_copy(
            with_pending_line=True
        )
        old_path = store_path_for(workspace, old_id)
        with (
            patch.object(
                role_launch_receipts,
                "_write_receipt",
                side_effect=OSError("crash before pending-unlink receipt write"),
            ),
            self.assertRaises(OSError),
            exclusive_file_lock(path, "role execution receipt"),
        ):
            finish_migration_copy_locked(path, self._receipt_for("reviewer"))

        # old_path MUST still exist so staged pendingLines were never dropped.
        self.assertTrue(old_path.is_file())
        self.assertTrue(store_path_for(workspace, new_id).is_file())
        self.assertEqual(self._receipt_for("reviewer")[MIGRATION]["phase"], "pending-copy")

        # Recovery completes write-before-unlink and preserves staged-line-1 in receipt.
        recover_held_store_migration(
            held_seat_ref(path, self._receipt_for("reviewer")), config=self.config
        )
        self.assertFalse(old_path.exists())
        recovered = self._receipt_for("reviewer")
        self.assertNotIn(MIGRATION, recovered)
        self.assertIn(
            "staged-line-1",
            {row["messageId"] for row in recovered.get("heldMessageLines", [])},
        )
        rows = json.loads(store_path_for(workspace, new_id).read_text(encoding="utf-8"))["messages"]
        self.assertEqual([row["id"] for row in rows], [s1])

    def test_pending_retry_guards_and_claim_mismatch_debt_persistence(self) -> None:
        manager, old_id, path, workspace = self._reserve_leaf()
        receipt = self._receipt_for("reviewer")
        ref = held_seat_ref(path, receipt)
        retry_b = str(uuid.uuid4())
        retry_c = str(uuid.uuid4())

        with self.subTest("record_pending_retry_agent refuses overwriting B with C"):
            record_pending_retry_agent(ref, retry_b, claim="claim-1")
            with self.assertRaises(AuthorityError):
                record_pending_retry_agent(ref, retry_c, claim="claim-2")
            self.assertEqual(self._receipt_for("reviewer")[PENDING_RETRY_AGENT_ID], retry_b)

        with self.subTest("record_pending_retry_agent refuses closed receipt"):
            closed_receipt = self._receipt_for("reviewer")
            closed_receipt["status"] = "rejected"
            _write_receipt(path, closed_receipt)
            with self.assertRaises(HeldSeatClosed):
                record_pending_retry_agent(ref, str(uuid.uuid4()), claim="claim-3")
            closed_receipt["status"] = "held"
            _write_receipt(path, closed_receipt)

        with self.subTest("claim mismatch after host creation persists live agent ID"):
            taken = hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Opening.",
                    reason="held-seat-unopened",
                ),
            )
            live_new = str(uuid.uuid4())
            with self.assertRaises(AuthorityError):
                commit_held_seat_opening(
                    ref,
                    claim="wrong-claim",
                    delivered_ids={taken["heldMessageId"]},
                    outcome=LaunchOutcome(
                        kind="created",
                        execution={"agentId": live_new, "status": "running"},
                    ),
                )
            after = self._receipt_for("reviewer")
            self.assertEqual(after[PENDING_RETRY_AGENT_ID], live_new)
            self.assertIn(live_new, after["detail"])

        with self.subTest("commit_held_seat_opening preserves unarchived B as archive debt"):
            self.setUp()
            manager, old_id, path, workspace = self._reserve_leaf()
            ref = held_seat_ref(path, self._receipt_for("reviewer"))
            unarchived_b = str(uuid.uuid4())
            record_pending_retry_agent(ref, unarchived_b, claim="c-1")
            taken = hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Opening.",
                    reason="held-seat-unopened",
                ),
            )
            store_path = store_path_for(workspace, old_id)
            store = json.loads(store_path.read_text(encoding="utf-8"))
            store["deliveryClaim"] = "c-1"
            store["deliveryClaimAt"] = datetime.now(UTC).isoformat()
            store["deliveryClaimIds"] = [taken["heldMessageId"]]
            store_path.write_text(json.dumps(store), encoding="utf-8")
            commit_held_seat_opening(
                ref,
                claim="c-1",
                delivered_ids={taken["heldMessageId"]},
                outcome=LaunchOutcome(
                    kind="created",
                    execution={"agentId": old_id, "status": "running"},
                ),
            )
            self.assertEqual(self._receipt_for("reviewer")["pendingArchiveAgentId"], unarchived_b)

    def test_unresolved_attempt_2_sweep_adopts_live_or_reopens_after_stale_claim(self) -> None:
        def seed_unresolved(
            *, stale_seconds: int, live_retry: bool
        ) -> tuple[str, str, Path, Path, str, str]:
            manager, old_id, path, workspace = self._reserve_leaf()
            retry_id = str(uuid.uuid4())
            receipt = self._receipt_for("reviewer")
            ref = held_seat_ref(path, receipt)
            first_msg_id = opening_first_message_id(
                ref.request_id, ref.agent_id, retry_id, receipt=receipt
            )
            if live_retry:
                self.runtime.agents[retry_id] = {
                    "id": retry_id,
                    "agentId": retry_id,
                    "status": "running",
                    "timeline": [first_msg_id],
                    "received": [],
                    "archivedAt": None,
                }
            m1 = hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Prompt M1.",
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
            store["deliveryClaim"] = "open-claim"
            store["deliveryClaimAt"] = (
                datetime.now(UTC) - timedelta(seconds=stale_seconds)
            ).isoformat()
            store["deliveryClaimIds"] = [m1["heldMessageId"]]
            store_path.write_text(json.dumps(store), encoding="utf-8")
            receipt = self._receipt_for("reviewer")
            receipt["heldOpenPending"] = True
            receipt[PENDING_RETRY_AGENT_ID] = retry_id
            _write_receipt(path, receipt)
            return old_id, retry_id, path, workspace, m1["heldMessageId"], s1["heldMessageId"]

        with self.subTest("live claim stays fenced with 0 creates"):
            _old_id, _retry_id, path, _ws, _m1, _s1 = seed_unresolved(
                stale_seconds=10, live_retry=True
            )
            creates = 0
            self.runtime.observer = lambda cmd, _p: (
                None if cmd != "agent-create" else self.fail("no create allowed")
            )
            res = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual((res["outcome"], creates), ("still-held", 0))

        with self.subTest("121s stale claim adopts live attempt 2 with 0 creates and migrates S1"):
            self.setUp()
            old_id, retry_id, path, workspace, _m1, s1 = seed_unresolved(
                stale_seconds=121, live_retry=True
            )
            self.runtime.observer = lambda cmd, _p: (
                None if cmd != "agent-create" else self.fail("no create allowed")
            )
            res = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual((res["outcome"], res["liveAgentId"]), ("opened", retry_id))
            updated = self._receipt_for("reviewer")
            self.assertEqual((updated["status"], updated["agentId"]), ("running", retry_id))
            self.assertTrue(host_port().owns_execution(updated["execution"]))
            self.assertTrue(updated["execution"].get("serverId"))
            self.assertTrue(updated["execution"].get("workspaceId"))
            self.assertTrue(updated["bindingConfirmation"]["retried"])
            self.assertIn(old_id, updated["bindingConfirmation"]["archivedAgentIds"])
            self.assertFalse(store_path_for(workspace, old_id).exists())
            rows = json.loads(store_path_for(workspace, retry_id).read_text(encoding="utf-8"))[
                "messages"
            ]
            self.assertEqual([row["id"] for row in rows], [s1])

    def test_archived_seat_and_pre_creation_crash_recovery(self) -> None:
        def seed_held_open(*, retry_id: str | None) -> tuple[str, Path, str, str]:
            manager, old_id, path, workspace = self._reserve_leaf()
            m1 = hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Prompt M1.",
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
            store["deliveryClaim"] = "open-claim"
            store["deliveryClaimAt"] = (datetime.now(UTC) - timedelta(seconds=121)).isoformat()
            store["deliveryClaimIds"] = [m1["heldMessageId"]]
            store_path.write_text(json.dumps(store), encoding="utf-8")
            receipt = self._receipt_for("reviewer")
            receipt["heldOpenPending"] = True
            if retry_id is not None:
                receipt[PENDING_RETRY_AGENT_ID] = retry_id
            _write_receipt(path, receipt)
            return old_id, path, m1["heldMessageId"], s1["heldMessageId"]

        with self.subTest("archived A + archived B settles seat-lost with 0 creates (R1-01)"):
            retry_id = str(uuid.uuid4())
            old_id, path, m1, s1 = seed_held_open(retry_id=retry_id)
            for aid in (old_id, retry_id):
                self.runtime.agents[aid] = {
                    "id": aid,
                    "agentId": aid,
                    "status": "closed",
                    "received": [],
                    "archivedAt": "2026-10-02T00:00:00.000Z",
                }
            calls_before = len(self.runtime.calls)
            res = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual(res["outcome"], "seat-lost")
            self.assertFalse(
                any(cmd == "agent-create" for cmd, _p in self.runtime.calls[calls_before:])
            )
            closed = self._receipt_for("reviewer")
            self.assertEqual(closed["status"], "rejected")
            self.assertEqual(
                [row["id"] for row in closed["heldStoreClosures"]["0"]["waitingMessages"]],
                [m1, s1],
            )

        with self.subTest("pre-creation crash without retry and absent A reopens cleanly"):
            self.setUp()
            _old_id, path, _m1, _s1 = seed_held_open(retry_id=None)
            res = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual(res["outcome"], "opened")
            self.assertEqual(self._receipt_for("reviewer")["status"], "running")

    def _seed_retry_open_state(
        self, *, agent_state: dict[str, Any], old_archived: bool = False
    ) -> tuple[str, str, Path, Path, str, str]:
        manager, old_id, path, workspace = self._reserve_leaf()
        retry_id = str(uuid.uuid4())
        self.runtime.agents[retry_id] = {"id": retry_id, "agentId": retry_id, **agent_state}
        if old_archived:
            self.runtime.agents[old_id] = {
                "id": old_id,
                "agentId": old_id,
                "status": "closed",
                "received": [],
                "archivedAt": "2026-10-02T00:00:00.000Z",
            }
        m1 = hold_message(
            workspace,
            old_id,
            HeldMessage(
                sender_line="From manager",
                sender_agent_id=manager.agent_id,
                text="Prompt M1 must arrive once.",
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
        store["deliveryClaim"] = "open-claim-proof"
        store["deliveryClaimAt"] = (datetime.now(UTC) - timedelta(seconds=121)).isoformat()
        store["deliveryClaimIds"] = [m1["heldMessageId"]]
        store_path.write_text(json.dumps(store), encoding="utf-8")
        receipt = self._receipt_for("reviewer")
        receipt["heldOpenPending"] = True
        receipt[PENDING_RETRY_AGENT_ID] = retry_id
        _write_receipt(path, receipt)
        return old_id, retry_id, path, workspace, m1["heldMessageId"], s1["heldMessageId"]

    def test_unopened_vs_accepted_but_reply_lost_never_drops_or_duplicates_prompt(self) -> None:
        with self.subTest("unopened live B (idle, lastTurn=none, received=[]) never deletes M1"):
            _old_id, retry_id, path, _ws, _m1, _s1 = self._seed_retry_open_state(
                agent_state={
                    "status": "idle",
                    "lastTurn": {"state": "none"},
                    "received": [],
                    "archivedAt": None,
                }
            )
            calls_before = len(self.runtime.calls)
            res = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual(res["outcome"], "opened")
            self.assertIsNotNone(self.runtime.agents[retry_id]["archivedAt"])
            prompts_with_m1 = [
                payload.get("prompt", "")
                for cmd, payload in self.runtime.calls[calls_before:]
                if cmd == "agent-create"
                and "Prompt M1 must arrive once." in payload.get("prompt", "")
            ]
            self.assertEqual(len(prompts_with_m1), 1)

        with self.subTest("unopened live B with old_id archived settles seat-lost preserving M1"):
            self.setUp()
            _old_id, retry_id, path, _ws, m1, s1 = self._seed_retry_open_state(
                agent_state={
                    "status": "idle",
                    "lastTurn": {"state": "none"},
                    "received": [],
                    "archivedAt": None,
                },
                old_archived=True,
            )
            calls_before = len(self.runtime.calls)
            res = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual(res["outcome"], "seat-lost")
            self.assertIsNotNone(self.runtime.agents[retry_id]["archivedAt"])
            closed = self._receipt_for("reviewer")
            waiting_ids = [row["id"] for row in closed["heldStoreClosures"]["0"]["waitingMessages"]]
            self.assertEqual(waiting_ids, [m1, s1])
            self.assertFalse(
                any(cmd == "agent-create" for cmd, _p in self.runtime.calls[calls_before:])
            )

        with self.subTest(
            "accepted-but-reply-lost B (timeline carries real :first-message ID) adopts with 0 prompts"
        ):
            self.setUp()
            _old_id, retry_id, path, workspace, _m1, s1 = self._seed_retry_open_state(
                agent_state={
                    "status": "idle",
                    "lastTurn": {"state": "replied", "text": "done"},
                    "received": [],
                    "archivedAt": None,
                }
            )
            receipt = self._receipt_for("reviewer")
            ref = held_seat_ref(path, receipt)
            self.runtime.agents[retry_id]["timeline"] = [
                opening_first_message_id(ref.request_id, ref.agent_id, retry_id, receipt=receipt)
            ]
            calls_before = len(self.runtime.calls)
            res = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual((res["outcome"], res["liveAgentId"]), ("opened", retry_id))
            self.assertFalse(
                any(cmd == "agent-create" for cmd, _p in self.runtime.calls[calls_before:])
            )
            rows = json.loads(store_path_for(workspace, retry_id).read_text(encoding="utf-8"))[
                "messages"
            ]
            self.assertEqual([row["id"] for row in rows], [s1])

    def test_absent_then_late_b_preserved_across_sweep_and_post_read_revalidation(self) -> None:
        with self.subTest("absent B keeps pendingRetryAgentId across sweep, then late B archives"):
            manager, old_id, path, workspace = self._reserve_leaf()
            retry_id = str(uuid.uuid4())
            hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Waiting while B creates.",
                    reason="held-seat-unopened",
                ),
            )
            store_path = store_path_for(workspace, old_id)
            store = json.loads(store_path.read_text(encoding="utf-8"))
            store["deliveryClaim"] = "claim-absent-b"
            store["deliveryClaimAt"] = (datetime.now(UTC) - timedelta(seconds=121)).isoformat()
            store_path.write_text(json.dumps(store), encoding="utf-8")
            receipt = self._receipt_for("reviewer")
            receipt["heldOpenPending"] = True
            receipt[PENDING_RETRY_AGENT_ID] = retry_id
            _write_receipt(path, receipt)

            calls_before = len(self.runtime.calls)
            swept = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual(swept["outcome"], "still-held")
            self.assertEqual(self._receipt_for("reviewer")[PENDING_RETRY_AGENT_ID], retry_id)
            self.assertFalse(
                any(cmd == "agent-create" for cmd, _p in self.runtime.calls[calls_before:])
            )

            # Now B appears late on the host and leaf archive settles it cleanly.
            self.runtime.agents[retry_id] = {
                "id": retry_id,
                "agentId": retry_id,
                "status": "running",
                "received": [],
                "archivedAt": None,
            }
            applied = self._archive_leaf(workspace, dry_run=False)
            self.assertEqual((applied["leftAlone"], applied["owed"]), ([], []), applied)
            self.assertIsNotNone(self.runtime.agents[retry_id]["archivedAt"])

        with self.subTest("post-read lock revalidation refuses clearing if claim changed mid-read"):
            self.setUp()
            manager, old_id, path, workspace = self._reserve_leaf()
            hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Waiting.",
                    reason="held-seat-unopened",
                ),
            )
            store_path = store_path_for(workspace, old_id)
            store = json.loads(store_path.read_text(encoding="utf-8"))
            store["deliveryClaim"] = "claim-v1"
            store["deliveryClaimAt"] = (datetime.now(UTC) - timedelta(seconds=121)).isoformat()
            store_path.write_text(json.dumps(store), encoding="utf-8")
            receipt = self._receipt_for("reviewer")
            receipt["heldOpenPending"] = True
            _write_receipt(path, receipt)

            real_probe = role_held_reconcile._probe_unresolved_candidates

            def mutate_claim_during_read(config: Any, candidates: list[str]) -> Any:
                res = real_probe(config, candidates)
                mutated = json.loads(store_path.read_text(encoding="utf-8"))
                mutated["deliveryClaim"] = "claim-v2"
                store_path.write_text(json.dumps(mutated), encoding="utf-8")
                return res

            with patch.object(
                role_held_reconcile,
                "_probe_unresolved_candidates",
                side_effect=mutate_claim_during_read,
            ):
                outcome = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual(outcome["outcome"], "still-held")
            self.assertTrue(self._receipt_for("reviewer").get("heldOpenPending"))

    def test_open_held_seat_no_answer_expires_claim_and_adopts_on_next_sweep(self) -> None:
        manager, old_id, path, workspace = self._reserve_leaf()
        retry_id = str(uuid.uuid4())
        m1 = hold_message(
            workspace,
            old_id,
            HeldMessage(
                sender_line="From manager",
                sender_agent_id=manager.agent_id,
                text="Prompt M1 before no-answer.",
                reason="held-seat-unopened",
            ),
        )
        receipt = self._receipt_for("reviewer")
        ref = held_seat_ref(path, receipt)
        self.runtime.agents[retry_id] = {
            "id": retry_id,
            "agentId": retry_id,
            "status": "running",
            "timeline": [
                opening_first_message_id(ref.request_id, ref.agent_id, retry_id, receipt=receipt)
            ],
            "received": [],
            "archivedAt": None,
        }

        def fake_no_answer(_config: Any, _call: Any, **kwargs: Any) -> LaunchOutcome:
            guard = kwargs.get("guard")
            if guard is not None:
                guard()
            policy = kwargs["execution"]
            if policy.on_retry_agent is not None:
                policy.on_retry_agent(retry_id)
            return LaunchOutcome(kind="no-answer", code="paseo_daemon_unreachable", message="lost")

        with patch.object(role_held_opening, "run_confirmed_launch", side_effect=fake_no_answer):
            first = drain_held(self.config, path, self._receipt_for("reviewer"))
        self.assertEqual(first["outcome"], "open-failed")
        store_after = json.loads(store_path_for(workspace, old_id).read_text(encoding="utf-8"))
        self.assertNotIn("deliveryClaimAt", store_after)
        self.assertEqual(store_after["deliveryClaimIds"], [m1["heldMessageId"]])

        adopted = drain_held(self.config, path, self._receipt_for("reviewer"))
        self.assertEqual((adopted["outcome"], adopted["liveAgentId"]), ("opened", retry_id))
        self.assertEqual(self._receipt_for("reviewer")["agentId"], retry_id)

    def test_closed_seat_pending_migration_never_creates_new_store(self) -> None:
        with self.subTest("settle_held_store settles pending-copy without writing new store"):
            _m, old_id, new_id, path, workspace, s1 = self._seed_pending_copy(
                with_pending_line=True
            )
            with patch.object(
                role_held_migration,
                "_write_store_file",
                side_effect=AssertionError("must not create new store on closure"),
            ):
                settlement = settle_held_store(
                    held_seat_ref(path, self._receipt_for("reviewer")), host_state="archived"
                )
            self.assertEqual(settlement.message_count, 1)
            self.assertFalse(store_path_for(workspace, old_id).exists())
            self.assertFalse(store_path_for(workspace, new_id).exists())
            closed = self._receipt_for("reviewer")
            self.assertEqual(
                [row["id"] for row in closed["heldStoreClosures"]["0"]["waitingMessages"]], [s1]
            )
            self.assertIn(
                "staged-line-1",
                {row["messageId"] for row in closed.get("heldMessageLines", [])},
            )

        with self.subTest("recover_held_store_migration on closed receipt never creates new store"):
            self.setUp()
            _m, old_id, new_id, path, workspace, _s1 = self._seed_pending_copy()
            receipt = self._receipt_for("reviewer")
            receipt["status"] = "rejected"
            path.write_text(json.dumps(receipt), encoding="utf-8")
            with patch.object(
                role_held_migration,
                "_write_store_file",
                side_effect=AssertionError("must not create new store on closed recovery"),
            ):
                recover_held_store_migration(
                    held_seat_ref(path, self._receipt_for("reviewer")), config=self.config
                )
            self.assertFalse(store_path_for(workspace, old_id).exists())
            self.assertFalse(store_path_for(workspace, new_id).exists())

        with self.subTest("LeafAgentArchive settles pending-copy with 0 new store and 0 queue"):
            self.setUp()
            _m, old_id, new_id, path, workspace, s1 = self._seed_pending_copy()
            with patch.object(
                role_held_migration,
                "_write_store_file",
                side_effect=AssertionError("archive must not create new store"),
            ):
                applied = self._archive_leaf(workspace, dry_run=False)
            self.assertEqual((applied["leftAlone"], applied["owed"]), ([], []), applied)
            self.assertFalse(store_path_for(workspace, old_id).exists())
            self.assertFalse(store_path_for(workspace, new_id).exists())
            self.assertNotIn(path, held_queue_receipts(self.config))
            closed = self._receipt_for("reviewer")
            self.assertEqual(
                [row["id"] for row in closed["heldStoreClosures"]["0"]["waitingMessages"]], [s1]
            )

    def test_archive_late_retry_uncertainty_two_target_cap_and_symlink_refusal(self) -> None:
        with self.subTest("late pendingRetryAgentId stays owed in preview and apply"):
            _m, _old_id, path, workspace = self._reserve_leaf()
            late_b = str(uuid.uuid4())
            record_pending_retry_agent(
                held_seat_ref(path, self._receipt_for("reviewer")), late_b, claim="c"
            )
            preview = self._archive_leaf(workspace, dry_run=True)
            self.assertIn(late_b, {row["agentId"] for row in preview["owed"]})
            applied = self._archive_leaf(workspace, dry_run=False)
            owed_b = [row for row in applied["owed"] if row["agentId"] == late_b]
            self.assertEqual(len(owed_b), 1)
            self.assertEqual(owed_b[0]["code"], "leaf_creation_pending")

        with self.subTest("3-way conflicting targets refused under hard <=2 ceiling"):
            self.setUp()
            _m, _old_id, path, workspace = self._reserve_leaf()
            receipt = self._receipt_for("reviewer")
            receipt["pendingArchiveAgentId"] = str(uuid.uuid4())
            receipt[PENDING_RETRY_AGENT_ID] = str(uuid.uuid4())
            _write_receipt(path, receipt)
            preview = self._archive_leaf(workspace, dry_run=True)
            self.assertTrue(
                any("conflicting archive targets" in row["reason"] for row in preview["leftAlone"]),
                preview["leftAlone"],
            )

        with self.subTest(
            "ordinary no-answer after create_unopened & open_confirmed archives retry"
        ):
            for phase, conf in (
                ("create_unopened", None),
                ("open_confirmed", {"status": "confirmed", "retried": True}),
            ):
                self.setUp()
                _m, _old_id, path, workspace = self._reserve_leaf()
                receipt = self._receipt_for("reviewer")
                receipt["status"] = "starting"
                _write_receipt(path, receipt)
                retry_id = str(uuid.uuid4())
                self.runtime.agents[retry_id] = {
                    "id": retry_id,
                    "agentId": retry_id,
                    "status": "running",
                    "received": [],
                    "archivedAt": None,
                }
                effective = {
                    **receipt["replayRequest"],
                    "agent": {**receipt["replayRequest"]["agent"], "agentId": retry_id},
                }
                with exclusive_file_lock(path, "role execution receipt"):
                    publish_launch_outcome(
                        path,
                        self._receipt_for("reviewer"),
                        receipt["replayRequest"],
                        LaunchOutcome(
                            kind="no-answer",
                            code="paseo_daemon_unreachable",
                            message=f"drop {phase}",
                            effective_launch_call=effective,
                            binding_confirmation=conf,
                        ),
                    )
                applied = self._archive_leaf(workspace, dry_run=False)
                self.assertEqual((applied["leftAlone"], applied["owed"]), ([], []), applied)
                self.assertIsNotNone(self.runtime.agents[retry_id]["archivedAt"])

        with self.subTest("symlinked unowned store in held-messages is refused in leftAlone"):
            self.setUp()
            _m, _old_id, _path, workspace = self._reserve_leaf()
            stranger = str(uuid.uuid4())
            decoy = self.root / "decoy.json"
            decoy.write_text('{"agentId": "decoy", "messages": []}', encoding="utf-8")
            store_path_for(workspace, stranger).parent.mkdir(parents=True, exist_ok=True)
            store_path_for(workspace, stranger).symlink_to(decoy)
            preview = self._archive_leaf(workspace, dry_run=True)
            self.assertTrue(
                any(stranger == row.get("agentId") for row in preview["leftAlone"]),
                preview["leftAlone"],
            )

    def test_migration_proof_verification_and_guarded_post_work(self) -> None:
        with self.subTest("missing survivorId absent from both stores fails closed"):
            _m, _old_id, _new_id, path, workspace, _s1 = self._seed_pending_copy()
            receipt = self._receipt_for("reviewer")
            receipt[MIGRATION]["survivorIds"].append("missing-survivor-id")
            path.write_text(json.dumps(receipt), encoding="utf-8")
            ref = held_seat_ref(path, self._receipt_for("reviewer"))
            with self.assertRaises(ValueError):
                preview_held_store_migration(ref)
            with self.assertRaises(ValueError):
                recover_held_store_migration(ref, config=self.config)
            preview = self._archive_leaf(workspace, dry_run=True)
            self.assertTrue(preview["leftAlone"])

        with self.subTest("mismatched deliveryClaim fails closed"):
            self.setUp()
            _m, old_id, _new_id, path, workspace, _s1 = self._seed_pending_copy()
            old_path = store_path_for(workspace, old_id)
            store = json.loads(old_path.read_text(encoding="utf-8"))
            store["deliveryClaim"] = "other-claim"
            old_path.write_text(json.dumps(store), encoding="utf-8")
            with self.assertRaises(ValueError):
                recover_held_store_migration(
                    held_seat_ref(path, self._receipt_for("reviewer")), config=self.config
                )

        with self.subTest("finish_migration_post_work catches sqlite error and leaves recoverable"):
            self.setUp()
            _m, _old_id, _new_id, path, _ws, _s1 = self._seed_pending_copy(
                phase="pending-reset-rekey"
            )
            ref = held_seat_ref(path, self._receipt_for("reviewer"))
            with (
                patch.object(
                    role_held_migration,
                    "complete_migration_reset_rekey",
                    side_effect=sqlite3.OperationalError("database is locked"),
                ),
                self.assertLogs(role_held_migration.logger, level="WARNING"),
            ):
                finish_migration_post_work(self.config, MigrationPostWork(ref, 1, True))
            self.assertEqual(
                self._receipt_for("reviewer")[MIGRATION]["phase"], "pending-reset-rekey"
            )

    def test_failed_apply_drain_honest_reporting_and_recipient_gone_staged_ends(self) -> None:
        with self.subTest("role_message reports receipt-update-failed when apply returns False"):
            manager, old_id, _path, _workspace = self._reserve_leaf()
            with patch.object(role_held_answers, "apply_drain_to_receipt", return_value=False):
                answer = send_role_message(
                    self.config,
                    RoleMessageCall(agent_id=old_id, text="Open but receipt apply fails."),
                    environment=manager.environment(),
                )
            RoleMessageResponse.model_validate(answer)
            self.assertEqual(
                (answer["status"], answer["heldReason"]), ("held", "receipt-update-failed")
            )
            self.assertIn("warning", answer)
            self.assertIn("do not resend", answer["detail"])

        with self.subTest("developer_delivery reports receipt-update-failed when apply fails"):
            self.setUp()
            _m, old_id, path, _ws = self._reserve_leaf()
            receipt = self._receipt_for("reviewer")
            delivery = DeveloperDelivery(
                config=self.config,
                agent_id=old_id,
                receipt_path=path,
                receipt=receipt,
                first_line="From developer",
                held_text="Dev message.",
                payload={"agentId": old_id, "messageId": str(uuid.uuid4()), "text": "Dev message."},
            )
            with patch.object(developer_delivery, "apply_drain_to_receipt", return_value=False):
                answer = deliver_or_hold(delivery)
            self.assertEqual((answer["state"], answer["reason"]), ("held", "receipt-update-failed"))
            self.assertIn("warning", answer)
            self.assertIn("do not resend", answer["detail"])

        with self.subTest("_recipient_gone retains staged pendingLines in receipt"):
            self.setUp()
            manager, old_id, path, workspace = self._reserve_leaf()
            receipt = self._receipt_for("reviewer")
            receipt["status"] = "running"
            receipt["hostAgentExists"] = True
            _write_receipt(path, receipt)
            hold_message(
                workspace,
                old_id,
                HeldMessage(
                    sender_line="From manager",
                    sender_agent_id=manager.agent_id,
                    text="Queued for gone seat.",
                    reason="recipient-in-turn",
                ),
            )
            old_path = store_path_for(workspace, old_id)
            store = json.loads(old_path.read_text(encoding="utf-8"))
            store["pendingLines"] = [
                {
                    "messageId": "staged-before-gone",
                    "senderAgentId": manager.agent_id,
                    "ended": "delivered",
                    "at": datetime.now(UTC).isoformat(),
                }
            ]
            old_path.write_text(json.dumps(store), encoding="utf-8")
            res = drain_held(self.config, path, self._receipt_for("reviewer"))
            self.assertEqual(res["outcome"], "recipient-gone")
            self.assertIn(
                "staged-before-gone",
                {
                    row["messageId"]
                    for row in self._receipt_for("reviewer").get("heldMessageLines", [])
                },
            )

    def test_sender_b_post_recovery_revalidation_and_migrated_held_reason(self) -> None:
        with self.subTest("Sender B replacement during unlocked recovery gap is rejected"):
            _m, old_id, new_id, path, _ws, _s1 = self._seed_pending_copy()
            stale_receipt = {**self._receipt_for("reviewer"), "agentId": old_id, "status": "held"}

            def replace_during_recovery(_ref: Any, **_kwargs: Any) -> MigrationPostWork:
                foreign = {**self._receipt_for("reviewer"), "requestId": str(uuid.uuid4())}
                path.write_text(json.dumps(foreign), encoding="utf-8")
                return MigrationPostWork(_ref, 0, False)

            with patch.object(
                role_held_reconcile,
                "recover_held_store_migration",
                side_effect=replace_during_recovery,
            ):
                outcome = drain_held(self.config, path, stale_receipt)
            self.assertEqual(outcome["outcome"], "recipient-archived")
            self.assertEqual(self.received(new_id), [])

        with self.subTest(
            "heldReason normalizes opening reasons when live_id != original_agent_id"
        ):
            self.setUp()
            manager, old_id, path, _ws = self._reserve_leaf()
            new_id = str(uuid.uuid4())
            fake_drain = {
                "outcome": "still-held",
                "liveAgentId": new_id,
                "detail": "Retried seat is in turn.",
            }
            with patch.object(paseo_role_tools, "drain_held", return_value=fake_drain):
                answer = send_role_message(
                    self.config,
                    RoleMessageCall(agent_id=old_id, text="Wait behind open."),
                    environment=manager.environment(),
                )
            self.assertEqual(answer["heldReason"], "recipient-in-turn")
            self.assertEqual(answer["recipientAgentId"], new_id)

            delivery = DeveloperDelivery(
                config=self.config,
                agent_id=old_id,
                receipt_path=path,
                receipt=self._receipt_for("reviewer"),
                first_line="From developer",
                held_text="Dev wait.",
                payload={"agentId": old_id, "messageId": str(uuid.uuid4()), "text": "Dev wait."},
            )
            with patch.object(developer_delivery, "drain_held", return_value=fake_drain):
                dev_answer = deliver_or_hold(delivery)
            self.assertEqual(dev_answer["reason"], "recipient-in-turn")

    def test_shared_reconciliation_dry_run_count_and_symlink_lock_refusal(self) -> None:
        _m, old_id, _new_id, _path, workspace, _s1 = self._seed_pending_copy()
        shared_config = replace(self.config, workspace_root=workspace)

        preview = reconcile_shared_held_stores(shared_config, dry_run=True, servers=[])
        self.assertEqual(preview["state"], "previewed")
        row = next(item for item in preview["stores"] if item["agentId"] == old_id)
        self.assertEqual((row["state"], row["waitingMessages"]), ("would-settle", 1))

        decoy = self.root / "lock-decoy"
        decoy.write_text("", encoding="utf-8")
        old_lock = Path(f"{store_path_for(workspace, old_id)}.lock")
        old_lock.unlink(missing_ok=True)
        old_lock.symlink_to(decoy)
        blocked = reconcile_shared_held_stores(shared_config, dry_run=True, servers=[])
        blocked_row = next(item for item in blocked["stores"] if item["agentId"] == old_id)
        self.assertEqual(blocked_row["state"], "preserved")
        old_lock.unlink()

        applied = reconcile_shared_held_stores(shared_config, dry_run=False, servers=[])
        applied_row = next(item for item in applied["stores"] if item["agentId"] == old_id)
        self.assertEqual((applied_row["state"], applied_row["waitingMessages"]), ("settled", 1))

        # Sweep smoke check: clean after migration.
        sweep = sweep_held_messages(self.config)
        self.assertIsInstance(sweep, dict)

    def test_closure_crash_pending_closure_unlink_preserves_rows_once(self) -> None:
        for drop_new_first in (False, True):
            with self.subTest(interrupted_between_unlinks=drop_new_first):
                self.setUp()
                _m, old_id, new_id, path, workspace, s1 = self._seed_pending_copy()
                old_store = json.loads(
                    store_path_for(workspace, old_id).read_text(encoding="utf-8")
                )
                store_path_for(workspace, new_id).write_text(
                    json.dumps({**old_store, "agentId": new_id}), encoding="utf-8"
                )
                # Simulate crash after closure write #1 (before unlinks, or between unlinks).
                receipt = self._receipt_for("reviewer")
                receipt["status"] = "rejected"
                receipt["heldWaiting"] = 0
                receipt[MIGRATION]["phase"] = "pending-closure-unlink"
                receipt["heldStoreClosures"] = {
                    "0": {
                        "closedAt": datetime.now(UTC).isoformat(),
                        "waitingMessages": [old_store["messages"][0]],
                    }
                }
                path.write_text(json.dumps(receipt), encoding="utf-8")
                if drop_new_first:
                    store_path_for(workspace, new_id).unlink()

                preview = self._archive_leaf(workspace, dry_run=True)
                self.assertEqual(preview["leftAlone"], [], preview)
                applied = self._archive_leaf(workspace, dry_run=False)
                self.assertEqual((applied["leftAlone"], applied["owed"]), ([], []), applied)
                self.assertFalse(store_path_for(workspace, old_id).exists())
                self.assertFalse(store_path_for(workspace, new_id).exists())
                closed = self._receipt_for("reviewer")
                self.assertNotIn(MIGRATION, closed)
                self.assertEqual(
                    [row["id"] for row in closed["heldStoreClosures"]["0"]["waitingMessages"]],
                    [s1],
                )

    def test_migration_generation_mismatch_and_pending_unlink_destination_coverage(self) -> None:
        with self.subTest("migration generation mismatch fails closed"):
            _m, _old_id, _new_id, path, _ws, _s1 = self._seed_pending_copy()
            receipt = self._receipt_for("reviewer")
            receipt[MIGRATION]["generation"] = int(receipt.get("heldStoreGeneration", 0)) + 1
            path.write_text(json.dumps(receipt), encoding="utf-8")
            ref = held_seat_ref(path, self._receipt_for("reviewer"))
            with self.assertRaises(AuthorityError):
                preview_held_store_migration(ref)
            with self.assertRaises(AuthorityError):
                recover_held_store_migration(ref, config=self.config)

        with self.subTest("missing or truncated destination at pending-unlink never unlinks old"):
            for mode in ("missing", "truncated"):
                self.setUp()
                _m, old_id, new_id, path, workspace, _s1 = self._seed_pending_copy(
                    phase="pending-unlink"
                )
                if mode == "truncated":
                    store_path_for(workspace, new_id).write_text(
                        json.dumps(
                            {"schema": "ar-held-messages/v1", "agentId": new_id, "messages": []}
                        ),
                        encoding="utf-8",
                    )
                with self.assertRaises(ValueError):
                    recover_held_store_migration(
                        held_seat_ref(path, self._receipt_for("reviewer")), config=self.config
                    )
                self.assertTrue(store_path_for(workspace, old_id).is_file())

    def test_prepare_drain_seat_identity_and_ordinary_b_replay_c_refusal_debt(self) -> None:
        with self.subTest("prepare_drain_seat refuses replaced receipt across unlocked reread"):
            _m, _old_id, _new_id, path, _ws, _s1 = self._seed_pending_copy()
            orig = self._receipt_for("reviewer")

            def replace_receipt(_ref: Any, **_kwargs: Any) -> MigrationPostWork:
                foreign = {**orig, "requestId": str(uuid.uuid4())}
                path.write_text(json.dumps(foreign), encoding="utf-8")
                return MigrationPostWork(_ref, 0, False)

            with (
                patch.object(
                    role_held_reconcile,
                    "recover_held_store_migration",
                    side_effect=replace_receipt,
                ),
                self.assertRaises(HeldSeatClosed) as raised,
            ):
                prepare_drain_seat(self.config, path, orig)
            self.assertEqual(raised.exception.reason, "receipt-moved")

        with self.subTest(
            "ordinary B no-answer replay -> B confirmation fail proposing C refuses cleanly"
        ):
            for b_still_live in (True, False):
                self.setUp()
                _m, _old_id, path, _ws = self._reserve_leaf()
                receipt = self._receipt_for("reviewer")
                retry_b = str(uuid.uuid4())
                retry_c = str(uuid.uuid4())
                receipt["status"] = "unknown"
                receipt["heldSeat"] = False
                receipt[PENDING_RETRY_AGENT_ID] = retry_b
                receipt["replayRequest"] = {
                    **receipt["replayRequest"],
                    "agent": {
                        **receipt["replayRequest"]["agent"],
                        "agentId": retry_b,
                        "prompt": "Start reviewer.",
                    },
                }
                _write_receipt(path, receipt)
                if b_still_live:
                    self.runtime.agents[retry_b] = {
                        "id": retry_b,
                        "agentId": retry_b,
                        "status": "running",
                        "received": [],
                        "archivedAt": None,
                    }

                def propose_c(
                    _config: Any, _call: Any, *, target_c: str = retry_c, **kwargs: Any
                ) -> LaunchOutcome:
                    kwargs["execution"].on_retry_agent(target_c)
                    raise AssertionError("C must not be created after overwrite refusal")

                with patch.object(
                    role_launch_receipts, "run_confirmed_launch", side_effect=propose_c
                ):
                    response = _run_prepared_launch(
                        self.config,
                        path,
                        self._receipt_for("reviewer"),
                        self._receipt_for("reviewer")["replayRequest"],
                    )
                self.assertEqual(response.status_code, 502)
                self.assertNotIn(retry_c, self.runtime.agents)
                after = self._receipt_for("reviewer")
                self.assertEqual(after["status"], "rejected")
                if b_still_live:
                    self.assertEqual(after["pendingArchiveAgentId"], retry_b)
                else:
                    self.assertNotIn("pendingArchiveAgentId", after)


if __name__ == "__main__":
    unittest.main()
