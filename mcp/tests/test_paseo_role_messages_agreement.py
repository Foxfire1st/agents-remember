"""Agreement-checked recipient resolution for role_message calls combining agent_id and role/refs."""

from __future__ import annotations

import unittest
import uuid
from typing import Any

from agents_remember.cli import paseo_role_tools, role_launch_receipts
from agents_remember.models.role_agents import RoleMessageCall
from agents_remember.models.role_identity import ROLE_ALIAS_NOTICE
from agents_remember.models.task_document_ref import TaskDocumentRef
from paseo_role_tools_test_support import (
    OTHER_LEAF,
    OTHER_MASTER,
    OTHER_SPRINT,
    RoleToolsTestCase,
    binding,
    selection_of,
)
from test_paseo_launch import LEAF_REF, MASTER_REF, SPRINT_REF


class RoleMessageRecipientAgreementTests(RoleToolsTestCase):
    """Agreeing agent_id + role/document-ref combinations accept; contradictions fail closed."""

    def test_matching_agent_id_with_role_and_document_refs_delivers_cleanly(self) -> None:
        _worker_request, worker = self.started("worker", status="idle")
        _manager_request, manager = self.started("manager", status="idle")
        _inv_request, investigator = self.started("investigator", status="idle")
        reviewer = binding("reviewer")
        cases: list[tuple[str, str, dict[str, Any]]] = [
            (
                "worker by agent_id + role without refs",
                worker,
                {"agent_id": worker, "role": "worker"},
            ),
            (
                "worker by agent_id + role + task_document_ref",
                worker,
                {"agent_id": worker, "role": "worker", "task_document_ref": LEAF_REF},
            ),
            (
                "worker by agent_id + task_document_ref without role",
                worker,
                {"agent_id": worker, "task_document_ref": LEAF_REF},
            ),
            (
                "worker by agent_id + role + full selection refs",
                worker,
                {"agent_id": worker, "role": "worker", **selection_of("worker")},
            ),
            (
                "manager by agent_id + role + master_document_ref",
                manager,
                {"agent_id": manager, "role": "manager", "master_document_ref": MASTER_REF},
            ),
            (
                "manager by agent_id + role + task_document_ref pointing to master task.json",
                manager,
                {"agent_id": manager, "role": "manager", "task_document_ref": MASTER_REF},
            ),
            (
                "manager by agent_id + role + agreeing master_document_ref and task_document_ref",
                manager,
                {
                    "agent_id": manager,
                    "role": "manager",
                    "master_document_ref": MASTER_REF,
                    "task_document_ref": MASTER_REF,
                },
            ),
            (
                "investigator by agent_id + system-specialist alias",
                investigator,
                {"agent_id": investigator, "role": "system-specialist"},
            ),
        ]
        for label, target_id, address in cases:
            with self.subTest(label):
                self.runtime.agents[target_id].update(status="idle", received=[])
                self.runtime.calls.clear()
                result = self.message(reviewer, f"ping: {label}", **address)
                self.assertEqual((result["ok"], result["status"]), (True, "accepted"))
                self.assertEqual(result["recipientAgentId"], target_id)
                self.assertEqual(len(self.received(target_id)), 1)
                if address.get("role") == "system-specialist":
                    self.assertIn(ROLE_ALIAS_NOTICE, result.get("warning", ""))

    def test_matching_agent_id_and_role_disambiguates_multiple_live_taskless_agents(self) -> None:
        _first, one = self.started("architect", status="idle")
        _second, two = self.started("architect", status="idle")
        worker = binding("worker")
        self.runtime.calls.clear()

        result = self.message(worker, "report ready", agent_id=two, role="architect")

        self.assertEqual(
            (result["ok"], result["status"], result["recipientAgentId"]), (True, "accepted", two)
        )
        self.assertEqual((self.received(one), len(self.received(two))), ([], 1))
        self.assertEqual([cmd for cmd, _p in self.runtime.calls], ["agent-send"])

    def test_matching_agent_id_and_role_holds_and_locates_store_for_busy_recipients(self) -> None:
        worker_request, worker = self.started("worker", status="running")
        self.runtime.agents[worker].update(steers=False, status="running", received=[])
        manager_request, manager = self.started("manager", status="running")
        self.runtime.agents[manager].update(steers=False, status="running", received=[])
        reviewer = binding("reviewer")

        with self.subTest("busy worker addressed by agent_id + role without refs"):
            result = self.message(reviewer, "held worker report", agent_id=worker, role="worker")
            self.assertEqual(
                (result["status"], result["heldReason"]), ("held", "recipient-in-turn")
            )
            self.assertEqual(result["recipientAgentId"], worker)
            self.assertEqual(self.received(worker), [])
            located = paseo_role_tools._locate_recipient_store(
                self.config,
                RoleMessageCall(text="lookup", agent_id=worker, role="worker"),
                worker,
            )
            self.assertIsNotNone(located)
            assert located is not None
            self.assertEqual(located[0], self.receipt_path(worker_request))
            self.runtime.agents[worker].update(status="idle", received=[])
            delivered = self.message(
                reviewer,
                "follow-up",
                agent_id=worker,
                role="worker",
                task_document_ref=LEAF_REF,
            )
            self.assertEqual(delivered["status"], "accepted")
            (combined,) = self.received(worker)
            self.assertIn("held worker report", combined)
            self.assertIn("follow-up", combined)

        with self.subTest("busy manager addressed by agent_id + role + task_document_ref"):
            result = self.message(
                reviewer,
                "held manager notice",
                agent_id=manager,
                role="manager",
                task_document_ref=MASTER_REF,
            )
            self.assertEqual(
                (result["status"], result["heldReason"]), ("held", "recipient-in-turn")
            )
            self.assertEqual(result["recipientAgentId"], manager)
            self.assertEqual(self.received(manager), [])
            located = paseo_role_tools._locate_recipient_store(
                self.config,
                RoleMessageCall(
                    text="lookup",
                    agent_id=manager,
                    role="manager",
                    task_document_ref=MASTER_REF,
                ),
                manager,
            )
            self.assertIsNotNone(located)
            assert located is not None
            self.assertEqual(located[0], self.receipt_path(manager_request))

        with self.subTest(
            "unfinished worker start addressed by agent_id + role + task_document_ref"
        ):
            saved = self.receipt(worker_request)
            role_launch_receipts._write_receipt(
                self.receipt_path(worker_request), {**saved, "status": "starting"}
            )
            self.runtime.agents[worker].update(status="idle", received=[])
            held = self.message(
                reviewer,
                "wait for start",
                agent_id=worker,
                role="worker",
                task_document_ref=LEAF_REF,
            )
            self.assertEqual((held["status"], held["heldReason"]), ("held", "start-unfinished"))
            self.assertEqual(held["recipientAgentId"], worker)
            role_launch_receipts._write_receipt(self.receipt_path(worker_request), saved)

    def test_contradicting_or_missing_addresses_fail_closed_with_zero_delivery(self) -> None:
        worker_request, worker = self.started("worker", status="idle")
        _manager_request, manager = self.started("manager", status="idle")
        _arch_request, architect = self.started("architect", status="idle")
        _inv_request, investigator = self.started("investigator", status="idle")
        caller_request, caller_agent = self.started("reviewer", status="idle")
        caller = binding("reviewer", caller_agent)

        # Record a terminal held-delivery line on the worker's receipt so we also prove a
        # non-UUID agent_id paired with role="worker" does not misroute readback to the worker.
        worker_receipt = self.receipt(worker_request)
        worker_receipt["heldRecentTerminal"] = [
            {
                "senderAgentId": caller.agent_id,
                "heldMessageId": "sentinel-held-id",
                "outcome": "undelivered",
            }
        ]
        role_launch_receipts._write_receipt(self.receipt_path(worker_request), worker_receipt)
        self.runtime.calls.clear()

        cases: dict[str, tuple[dict[str, Any], str, str | None]] = {
            "wrong role for worker": (
                {"agent_id": worker, "role": "manager"},
                "has role 'worker', which contradicts requested role 'manager'",
                worker,
            ),
            "system-specialist alias on worker": (
                {"agent_id": worker, "role": "system-specialist"},
                "contradicts requested role 'system-specialist' (canonical 'investigator')",
                worker,
            ),
            "wrong task_document_ref for worker": (
                {"agent_id": worker, "role": "worker", "task_document_ref": OTHER_LEAF},
                f"contradicts supplied task_document_ref={OTHER_LEAF.key}",
                worker,
            ),
            "wrong task_document_ref without role": (
                {"agent_id": worker, "task_document_ref": OTHER_LEAF},
                f"contradicts supplied task_document_ref={OTHER_LEAF.key}",
                worker,
            ),
            "wrong master_document_ref for manager": (
                {"agent_id": manager, "role": "manager", "master_document_ref": OTHER_MASTER},
                f"contradicts supplied master_document_ref={OTHER_MASTER.key}",
                manager,
            ),
            "wrong task_document_ref on manager (leaf ref)": (
                {"agent_id": manager, "role": "manager", "task_document_ref": LEAF_REF},
                f"contradicts supplied task_document_ref={LEAF_REF.key}",
                manager,
            ),
            "manager matching master_document_ref with wrong task_document_ref": (
                {
                    "agent_id": manager,
                    "role": "manager",
                    "master_document_ref": MASTER_REF,
                    "task_document_ref": OTHER_MASTER,
                },
                f"contradicts supplied task_document_ref={OTHER_MASTER.key}",
                manager,
            ),
            "manager wrong master_document_ref with matching task_document_ref": (
                {
                    "agent_id": manager,
                    "role": "manager",
                    "master_document_ref": OTHER_MASTER,
                    "task_document_ref": MASTER_REF,
                },
                f"contradicts supplied master_document_ref={OTHER_MASTER.key}",
                manager,
            ),
            "wrong sprint_document_ref for worker": (
                {"agent_id": worker, "role": "worker", "sprint_document_ref": OTHER_SPRINT},
                f"contradicts supplied sprint_document_ref={OTHER_SPRINT.key}",
                worker,
            ),
            "task_document_ref on taskless architect": (
                {"agent_id": architect, "role": "architect", "task_document_ref": LEAF_REF},
                "has no task_document_ref in its recorded selection",
                architect,
            ),
            "task_document_ref on taskless investigator": (
                {"agent_id": investigator, "role": "investigator", "task_document_ref": LEAF_REF},
                "has no task_document_ref in its recorded selection",
                investigator,
            ),
            "non-UUID agent_id with role and refs": (
                {"agent_id": "not-a-uuid", "role": "worker", **selection_of("worker")},
                "AR agent ids are UUIDs",
                None,
            ),
            "unknown UUID agent_id with role and refs": (
                {"agent_id": str(uuid.uuid4()), "role": "worker", **selection_of("worker")},
                "No role execution of this AR line",
                None,
            ),
            "neither agent_id nor role": (
                {},
                "Neither agent_id nor role was supplied",
                None,
            ),
            "bare task_document_ref without agent_id or role": (
                {"task_document_ref": LEAF_REF},
                "Neither agent_id nor role was supplied",
                None,
            ),
            "bare master_document_ref without agent_id or role": (
                {"master_document_ref": MASTER_REF},
                "Neither agent_id nor role was supplied",
                None,
            ),
            "self-send with matching role and refs": (
                {"agent_id": caller_agent, "role": "reviewer", "task_document_ref": LEAF_REF},
                "is the calling agent itself",
                None,
            ),
        }

        for label, (address, expected_detail, expected_agent_id) in cases.items():
            with self.subTest(label):
                result = self.refusal(self.message(caller, **address), "recipient-not-found")
                self.assertIn(expected_detail, result["detail"])
                if expected_agent_id is not None:
                    self.assertEqual(result.get("recipientAgentId"), expected_agent_id)
                if label == "non-UUID agent_id with role and refs":
                    self.assertNotIn("recentTerminal", result)

        # Standalone-master leaf receipt (sprintDocumentRef=None) refuses supplied sprint_document_ref.
        standalone_receipt = {
            **worker_receipt,
            "selection": {
                **worker_receipt["selection"],
                "sprintDocumentRef": None,
            },
        }
        role_launch_receipts._write_receipt(self.receipt_path(worker_request), standalone_receipt)
        with self.subTest("sprint_document_ref on standalone-master leaf role"):
            result = self.refusal(
                self.message(
                    caller,
                    agent_id=worker,
                    role="worker",
                    sprint_document_ref=SPRINT_REF,
                ),
                "recipient-not-found",
            )
            self.assertIn("has no sprint_document_ref in its recorded selection", result["detail"])
            self.assertEqual(result.get("recipientAgentId"), worker)

        # Cross-repository mismatch refuses even when the path matches.
        other_repo_leaf = TaskDocumentRef(repository="other-repo", path=LEAF_REF.path)
        with self.subTest("different repository with same path"):
            result = self.refusal(
                self.message(
                    caller,
                    agent_id=worker,
                    role="worker",
                    task_document_ref=other_repo_leaf,
                ),
                "recipient-not-found",
            )
            self.assertIn(other_repo_leaf.key, result["detail"])
            self.assertEqual(result.get("recipientAgentId"), worker)

        self.assertEqual(self.runtime.calls, [])
        for target in (worker, manager, architect, investigator, caller_agent):
            self.assertEqual(self.received(target), [])
        del caller_request

    def test_document_bound_investigator_matches_master_ref_and_refuses_task_ref(self) -> None:
        inv_request, inv_id = self.started("investigator", status="idle")
        receipt = self.receipt(inv_request)
        receipt["selection"] = {
            "role": "investigator",
            "sprintDocumentRef": None,
            "masterDocumentRef": MASTER_REF.model_dump(mode="json"),
            "taskDocumentRef": None,
        }
        role_launch_receipts._write_receipt(self.receipt_path(inv_request), receipt)
        self.runtime.agents[inv_id].update(status="idle", received=[])
        self.runtime.calls.clear()

        with self.subTest("matching master_document_ref and system-specialist alias accepts"):
            accepted = self.message(
                binding("manager"),
                "check findings",
                agent_id=inv_id,
                role="system-specialist",
                master_document_ref=MASTER_REF,
            )
            self.assertEqual((accepted["ok"], accepted["status"]), (True, "accepted"))
            self.assertEqual(accepted["recipientAgentId"], inv_id)
            self.assertIn(ROLE_ALIAS_NOTICE, accepted.get("warning", ""))
            self.assertEqual(len(self.received(inv_id)), 1)

        with self.subTest("task_document_ref on document-bound investigator refuses"):
            self.runtime.agents[inv_id].update(status="idle", received=[])
            self.runtime.calls.clear()
            refused = self.refusal(
                self.message(
                    binding("manager"),
                    "wrong slot",
                    agent_id=inv_id,
                    role="investigator",
                    task_document_ref=MASTER_REF,
                ),
                "recipient-not-found",
            )
            self.assertIn("has no task_document_ref in its recorded selection", refused["detail"])
            self.assertEqual(refused.get("recipientAgentId"), inv_id)
            self.assertEqual(self.runtime.calls, [])
            self.assertEqual(self.received(inv_id), [])


if __name__ == "__main__":
    unittest.main()
