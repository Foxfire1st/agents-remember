"""PNT-R06: role_message wait follow-up and wire vocabulary tests, against a fake bridge."""

from __future__ import annotations

import unittest
from typing import Any, get_args

from agents_remember.models.role_agents import RoleMessageRefusal, RoleMessageStatus
from paseo_role_tools_test_support import TURN
from test_paseo_role_tools import RoleToolsTestCase


class RoleMessageWaitTests(RoleToolsTestCase):
    def test_a_wait_returns_the_outcome_of_the_turn_that_consumed_the_message(self) -> None:
        _request, worker = self.started(status="idle")
        ended = {"state": "ended", "text": "The plan: read, change, test.", "textTruncated": False}
        outcomes: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
            "turn-finished": (
                {**ended, "outcome": "finished"},
                {"text": "The plan: read, change, test.", "textTruncated": False},
            ),
            "turn-failed": (
                {
                    "state": "ended",
                    "outcome": "failed",
                    "text": None,
                    "textTruncated": False,
                    "error": "usage limit",
                },
                {"text": None, "textTruncated": False},
            ),
            "turn-cancelled": (
                {"state": "ended", "outcome": "cancelled", "text": None, "textTruncated": False},
                {"text": None, "textTruncated": False},
            ),
            "permission-pending": (
                {"state": "permission", "permission": "Bash"},
                {"permission": "Bash"},
            ),
        }
        for status, (answer, fields) in outcomes.items():
            with self.subTest(status):
                self.runtime.agents[worker].update(status="idle", received=[])
                self.runtime.calls.clear()
                still = {"state": "running", "turnId": TURN}
                self.waits = [still, still, answer]
                self.clock = 0.0

                result = self.message(self.architect, agent_id=worker, wait=True)

                self.assertEqual((result["ok"], result["status"]), (True, status))
                self.assertEqual({key: result.get(key) for key in fields}, fields)
                self.assertEqual(result["waitedSeconds"], 120)
                (message_id,) = self.message_ids(worker)
                named = {"agentId": worker, "messageId": message_id, "turnId": TURN}
                self.assertEqual(self.waited(), [{**named, "waitMs": 40000}] * 3)
        self.assertIn(
            "usage limit", self.message_with([outcomes["turn-failed"][0]], worker)["detail"]
        )
        self.assertIn(
            "Bash", self.message_with([outcomes["permission-pending"][0]], worker)["detail"]
        )
        self.assertEqual(
            self.message_with([outcomes["turn-finished"][0]], worker)["detail"],
            "The recipient's turn finished; text is its final text. A finished turn is not AR "
            "acceptance of any requirement.",
        )
        with self.subTest("the recipient became unavailable during the wait"):
            result = self.message_with([{"state": "unavailable", "reason": "archived"}], worker)
            self.assertEqual(result["status"], "turn-cancelled")
            self.assertIn("archived", result["detail"])

    def test_a_wait_follows_the_message_into_the_turn_that_consumes_it(self) -> None:
        _request, worker = self.started(status="idle")
        done = {
            "state": "ended",
            "outcome": "finished",
            "text": "DONE-C",
            "textTruncated": False,
            "laterTurn": True,
        }
        self.waits = [
            {"state": "running", "turnId": TURN},
            {"state": "running", "turnId": "turn-8"},
            {"state": "running", "turnId": None},
            done,
        ]

        result = self.message(self.architect, agent_id=worker, wait=True)

        self.assertEqual(
            (result["status"], result["taken"], result["text"], result["waitedSeconds"]),
            ("turn-finished", "started", "DONE-C", 160),
        )
        (message_id,) = self.message_ids(worker)
        self.assertEqual(
            [(wait["turnId"], wait.get("steered"), wait["messageId"]) for wait in self.waited()],
            [(turn, None, message_id) for turn in (TURN, TURN, "turn-8", "turn-8")],
        )
        self.assertEqual(
            result["detail"],
            "The recipient's turn finished; text is its final text. A finished turn is not AR "
            "acceptance of any requirement.",
        )
        with self.subTest("the turn that consumed the message cannot be told: no text"):
            undecided = {"state": "undecided", "reason": "no turn followed"}
            for waits in ([undecided], [{"state": "running", "turnId": "turn-8"}, undecided]):
                self.runtime.agents[worker].update(status="idle", received=[])
                self.runtime.calls.clear()
                self.waits = list(waits)
                self.clock = 0.0
                result = self.message(self.architect, agent_id=worker, wait=True)
                self.assertEqual((result["ok"], result["status"]), (True, "accepted"))
                self.assertEqual(result["waitedSeconds"], 40 * len(waits))
                self.assertIn("could not be told", result["detail"])
                self.assertIn("(no turn followed)", result["detail"])
                self.assertIn(
                    "The message stays delivered; the reply must be read later", result["detail"]
                )
                self.assertNotIn("text", result)
                self.assertEqual(len(self.received(worker)), 1)
        with self.subTest("the send could not name the turn: the wait names none"):
            self.runtime.agents[worker].update(taken=None)
            self.route_messages(self.runtime_that_names_no_turn)
            self.message_with([{"state": "running", "turnId": "turn-9"}, done], worker)
            self.assertEqual([wait.get("turnId") for wait in self.waited()], [None, "turn-9"])

    def runtime_that_names_no_turn(
        self, config: Any, command: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        reply = self.runtime(config, command, payload)
        if "delivery" in reply:
            reply["delivery"]["turnId"] = None
        return reply

    def message_with(
        self, waits: list[dict[str, Any]], worker: str, status: str = "idle", **call: Any
    ) -> dict[str, Any]:
        self.runtime.agents[worker].update(status=status, received=[])
        self.runtime.calls.clear()
        self.waits = list(waits)
        self.clock = 0.0
        return self.message(self.architect, agent_id=worker, wait=True, **call)

    def test_a_wait_that_times_out_leaves_the_message_delivered(self) -> None:
        _request, worker = self.started(status="idle")
        cases: list[tuple[str, int | None, int]] = [
            ("the default", None, 300),
            ("the caller's", 50, 50),
            ("the maximum", 5000, 1800),
        ]
        for label, timeout_seconds, seconds in cases:
            with self.subTest(label):
                result = (
                    self.message_with([], worker)
                    if timeout_seconds is None
                    else self.message_with([], worker, timeout_seconds=timeout_seconds)
                )

                self.assertEqual((result["ok"], result["status"]), (True, "timeout"))
                self.assertEqual(result["waitedSeconds"], seconds)
                self.assertIn(f"did not end within {seconds} seconds", result["detail"])
                self.assertIn(
                    "The message stays delivered; the reply must be read later", result["detail"]
                )
                self.assertEqual(len(self.received(worker)), 1)
                slices = [
                    payload["waitMs"]
                    for command, payload in self.runtime.calls
                    if command == "agent-wait"
                ]
                self.assertTrue(all(0 < value <= 40000 for value in slices), slices)
                self.assertEqual(sum(slices), seconds * 1000)
        with self.subTest("the host gives no answer during the wait"):
            self.runtime.fail("agent-wait", "paseo_daemon_unreachable", "connection refused")
            result = self.message_with([], worker)
            self.assertEqual(result["status"], "timeout")
            self.assertIn("the host gave no answer (paseo_daemon_unreachable)", result["detail"])
            self.assertEqual(len(self.received(worker)), 1)
        with self.subTest("without wait nothing waits"):
            self.runtime.agents[worker].update(status="idle", received=[])
            self.runtime.calls.clear()
            self.assertEqual(self.message(self.architect, agent_id=worker)["status"], "accepted")
            self.assertNotIn("agent-wait", [command for command, _p in self.runtime.calls])

    def test_the_results_and_refusals_are_exactly_the_named_ones(self) -> None:
        self.assertEqual(
            set(get_args(RoleMessageStatus)),
            {
                "accepted",
                "held",
                "turn-finished",
                "turn-failed",
                "turn-cancelled",
                "permission-pending",
                "timeout",
                "refused",
            },
        )
        self.assertEqual(
            set(get_args(RoleMessageRefusal)),
            {
                "recipient-busy",
                "recipient-not-found",
                "recipient-archived",
                "seat-lost",
                "recipient-ambiguous",
                "recipient-cannot-be-resumed",
                "investigator-capacity",
                "scope-check-failed",
                "caller-has-no-binding",
                "no-paseo-runtime-configured",
                "host-unreachable",
                "message-too-long",
                "message-file-failed",
                "settings-invalid",
            },
        )


if __name__ == "__main__":
    unittest.main()
