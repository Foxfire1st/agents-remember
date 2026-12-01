"""Repeats, replaced executions and reply checks of the role launch, against the fake bridge."""

from __future__ import annotations

import copy
import hashlib
import json
import unittest
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch

import test_paseo_launch as launch
from agents_remember.application.role_launch_context import selection_binding
from agents_remember.cli import (
    paseo_launch,
    role_launch_receipts,
    role_launch_routes,
    role_start_execution,
)
from agents_remember.cli.paseo_launch import PASEO_AGENT_KIND, agent_title
from agents_remember.cli.role_handover_artifacts import artifact_line
from agents_remember.cli.role_launch_preparation import RoleHandoverRequest
from agents_remember.cli.role_launch_receipts import _message_binding_projection_reference
from agents_remember.models.role_launcher import RoleDispatchRequest, RoleLauncherOptionsRequest
from agents_remember.tasks.document_refs import ResolvedTaskDocument
from fastapi import HTTPException

SCHEMA = "ar-role-execution/v1"


class RepeatTestCase(launch.PaseoLaunchTestCase):
    """The launch fixture, with a capsule that can change and a count of the compilations."""

    def setUp(self) -> None:
        self.capsule = "capsule-digest"
        self.compilations = 0
        super().setUp()

    def compile_handover(self, request: RoleHandoverRequest) -> dict[str, Any]:
        assert request.request_id is not None
        self.compilations += 1
        prepared = super().compile_handover(request)
        binding = {
            **prepared["messageBindingProjection"]["binding"],
            "capsuleDigest": self.capsule,
            "selection": selection_binding(request.context),
        }
        prepared["capsuleDigest"] = self.capsule
        prepared["messageBindingProjection"] = {
            "requestId": str(request.request_id),
            "binding": binding,
            **_message_binding_projection_reference(self.config, request.request_id, binding),
        }
        return prepared

    def change_what_a_launch_is_compiled_from(self) -> None:
        """Edit every selected task document, the capsule and the first message."""

        for name in ("sprint", "master", "leaf"):
            resolved: ResolvedTaskDocument = getattr(self, name)
            edited = resolved.document.model_copy(
                update={"title": f"{resolved.document.title}, edited {uuid.uuid4().hex[:6]}"}
            )
            setattr(
                self,
                name,
                ResolvedTaskDocument(ref=resolved.ref, path=resolved.path, document=edited),
            )
        self.capsule = f"capsule-digest-{uuid.uuid4().hex[:6]}"
        self.prompt = f"A first message compiled later ({self.capsule})."

    def binding_directory(self) -> Path:
        reports = self.config.coordination_root / "notes" / "reports"
        return reports / "paseo-native-executions" / "message-bindings"

    def binding_files(self) -> set[str]:
        return {path.stem for path in self.binding_directory().glob("*.json")}

    def binding_bytes(self, request: Any) -> bytes:
        return (self.binding_directory() / f"{request.request_id}.json").read_bytes()

    def launch_that_stays_starting(self, request: Any) -> dict[str, Any]:
        """A launch whose process ends after its receipt is written; returns that receipt."""

        crash = RuntimeError("the process ended here")
        with (
            patch.object(paseo_launch, "run_launch_call", side_effect=crash),
            self.assertRaises(RuntimeError),
        ):
            self.dispatch(request)
        return self.receipt(request)

    def free_seat_for(self, role: str) -> None:
        """Free one seat for the next first launch (MIK-R100 rule 9).

        One seat holds one agent until that agent is archived, so a test that
        launches one seat after another archives the recorded holder first; an
        agent-less receipt of a settled launch is archived with it. The next
        launch still takes over from what is written (rule 9): it names the
        earlier agent's report paths in its handover.
        """

        probe = self.request(role)
        path = self.receipt_path(probe)
        if not path.exists():
            return
        current = self.receipt(probe)
        execution = current.get("execution")
        agent_id = (
            execution.get("agentId")
            if isinstance(execution, dict) and execution.get("kind") == PASEO_AGENT_KIND
            else None
        )
        if isinstance(agent_id, str) and agent_id in self.runtime.agents:
            self.runtime.agents[agent_id]["archivedAt"] = "2026-10-02T02:00:00.000Z"
        elif current.get("status") in {"starting", "unknown"}:
            role_launch_receipts._archive_receipt(path, current)

    @staticmethod
    def successor_note(predecessor: dict[str, Any] | None) -> str:
        """The handover note a launch on a used seat carries (MIK-R100 rule 9)."""

        if predecessor is None:
            return ""
        execution = predecessor.get("execution")
        agent = (
            execution.get("agentId")
            if isinstance(execution, dict) and isinstance(execution.get("agentId"), str)
            else None
        )
        earlier = predecessor.get("report")
        paths = (
            f"its earlier report paths are {earlier.get('path')} "
            f"(canonical {earlier.get('canonicalPath')}). "
            if isinstance(earlier, dict) and earlier.get("path")
            else f"its earlier request id is {predecessor.get('requestId')}. "
        )
        return (
            f"\nSuccessor start: this seat replaces agent {agent}; {paths}"
            "Take over from what is written there."
        )

    def seat_predecessor(self, role: str) -> dict[str, Any] | None:
        """The receipt waiting at one seat, if any, before the next first launch."""

        path = self.receipt_path(self.request(role))
        if not path.exists():
            return None
        return self.receipt(self.request(role))

    def expected_first_message(self, request: Any, body: str) -> str:
        """The sent message for one artifact body: the body, then the suffix line naming both files."""

        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        reference = {**self.artifact(request), "sha256": digest}
        handover_file, _content = self.planned_handover(request)
        return f"{body}\n{artifact_line(reference, handover_file)}"


class RepeatAfterChangeTests(RepeatTestCase):
    def _assert_replayed_create_calls(
        self,
        created: list[dict[str, Any]],
        saved: dict[str, Any],
        expected_message: str,
        artifact: Path,
    ) -> None:
        self.assertEqual(len(created), 2)
        create_call, send_call = created
        self.assertNotIn("prompt", create_call)
        self.assertEqual(
            (create_call["agentId"], send_call["agentId"], send_call["prompt"]),
            (saved["agentId"], saved["agentId"], expected_message),
        )
        stored = saved["replayRequest"]["agent"]
        self.assertEqual(
            {key: create_call[key] for key in stored if key != "prompt"},
            {key: value for key, value in stored.items() if key != "prompt"},
        )
        self.assertEqual({key: send_call[key] for key in stored}, stored)
        self.assertTrue(send_call["skipToolServerWait"])
        self.assertIn("agents-remember-task", stored["mcpServers"])
        self.assertIn(artifact.as_posix(), stored["systemPrompt"])

    def test_a_repeat_is_answered_from_its_receipt_whatever_changed_since_the_launch(self) -> None:
        cases = [
            (role, state)
            for role in ("worker", "manager", "architect")
            for state in ("unknown", "starting", "running")
        ]
        for role, state in cases:
            with self.subTest(role=role, state=state):
                # One seat holds one agent: free the seat the previous case left.
                # The next launch still takes over from what is written (rule 9).
                predecessor = self.seat_predecessor(role)
                self.free_seat_for(role)
                request = self.request(role)
                # What the launch stores and sends: the compiled message behind the line that
                # names its artifact. The artifact holds the compiled message alone.
                compiled_at_launch = self.prompt
                expected_artifact = compiled_at_launch + self.successor_note(predecessor)
                expected_message = self.expected_first_message(request, expected_artifact)
                artifact = Path(self.artifact(request)["path"])
                if state == "unknown":
                    self.runtime.fail("agent-create", "paseo_bridge_timeout", after_effect=True)
                    self.assertEqual(self.dispatch(request)[1]["status"], "unknown")
                elif state == "starting":
                    crash = RuntimeError("the backend process ended here")
                    with (
                        patch.object(paseo_launch, "run_launch_call", side_effect=crash),
                        self.assertRaises(RuntimeError),
                    ):
                        self.dispatch(request)
                else:
                    self.assertEqual(self.dispatch(request)[1]["status"], "running")
                saved = self.receipt(request)
                self.assertEqual(saved["status"], state)
                written = artifact.stat()
                compiled = self.compilations
                self.runtime.calls.clear()

                self.change_what_a_launch_is_compiled_from()
                with patch.object(
                    launch.role_launch_preparation,
                    "read_host_role",
                    side_effect=AssertionError("changed host role must not be read by a repeat"),
                ):
                    status, public = self.dispatch(request)

                self.assertEqual((status, public["status"]), (200, "running"))
                self.assertEqual(public["execution"]["agentId"], saved["agentId"])
                self.assertEqual(self.compilations, compiled, "a repeat is not compiled again")
                created = [call[1] for call in self.runtime.calls if call[0] == "agent-create"]
                if state == "running":
                    # A launch that is resolved is not repeated; its agent is read once.
                    self.assertEqual(
                        self.runtime.calls, [("agent-state", {"agentId": saved["agentId"]})]
                    )
                else:
                    # The stored call runs again unchanged: eager confirmation creates the
                    # seat first without prompt, confirms its binding, then sends the saved
                    # first message with its artifact line, recovery note and tool server.
                    self._assert_replayed_create_calls(created, saved, expected_message, artifact)
                    self.assertEqual(
                        [
                            payload
                            for command, payload in self.runtime.calls
                            if command == "workspace-open"
                        ],
                        [saved["replayRequest"]["workspace"]],
                    )
                # The artifact holds what was compiled at the launch, with the
                # successor note when the seat had a predecessor (rule 9). The repeat
                # neither wrote it again nor compared it with what a compilation
                # would give now.
                self.assertEqual(artifact.read_text(encoding="utf-8"), expected_artifact)
                self.assertNotEqual(self.prompt, compiled_at_launch)
                self.assertEqual(
                    (artifact.stat().st_ino, artifact.stat().st_mtime_ns),
                    (written.st_ino, written.st_mtime_ns),
                )
                agents = [
                    agent
                    for agent in self.runtime.agents.values()
                    if agent["labels"]["ar.request-id"] == str(request.request_id)
                ]
                self.assertEqual([agent["id"] for agent in agents], [saved["agentId"]])
                # The rules that protect a request id still hold after the change.
                changed = self.request(role, request.request_id, agentId="codex", effortId="high")
                self.assertIn("already bound to different", str(self.refused(changed).detail))
                other = "investigator" if role == "architect" else "reviewer"
                elsewhere = self.refused(self.request(other, request.request_id))
                self.assertIn("already bound to another AR role selection", str(elsewhere.detail))
                self.close_execution(request, "completed")


class WorkspacePlacementTests(RepeatTestCase):
    def test_roles_share_one_task_workspace_and_saved_placement(self) -> None:
        executions = []
        for role in ("worker", "reviewer", "curator"):
            request = self.request(role)
            self.runtime.fail("agent-create", "paseo_bridge_timeout", after_effect=True)
            self.assertEqual(self.dispatch(request)[1]["status"], "unknown")
            saved = self.receipt(request)["replayRequest"]["workspace"]
            self.assertEqual(saved["task"]["key"], launch.LEAF_REF.key)
            self.assertEqual(saved["masterProject"]["key"], launch.MASTER_REF.key)
            executions.append(self.dispatch(request)[1]["execution"])
        self.assertEqual(len({item["workspaceId"] for item in executions}), 1)
        self.assertEqual(len({item["agentId"] for item in executions}), 3)
        self.assertEqual(len(self.runtime.workspaces), 1)

    def test_persisted_cwd_only_launch_is_replayed_without_new_placement(self) -> None:
        request = self.request("manager")
        with (
            patch.object(paseo_launch, "run_launch_call", side_effect=RuntimeError("crash")),
            self.assertRaises(RuntimeError),
        ):
            self.dispatch(request)
        saved = self.receipt(request)
        original = {"cwd": self.config.workspace_root.resolve().as_posix()}
        saved["replayRequest"]["workspace"] = original
        self.receipt_path(request).write_text(json.dumps(saved), encoding="utf-8")
        status, public = self.dispatch(request)
        self.assertEqual((status, public["status"]), (200, "running"))
        self.assertEqual(self.runtime.launch_calls()[0], ("workspace-open", original))
        self.assertNotIn("ar.task-ref", self.agent_of(request)["labels"])


class ReplacedExecutionTests(RepeatTestCase):
    def test_a_start_without_a_receipt_archives_the_agent_of_the_newest_archived_receipt(
        self,
    ) -> None:
        first = self.request("worker")
        self.dispatch(first)
        closed = self.close_execution(first, "completed")
        old_agent = closed["execution"]["agentId"]
        path = self.receipt_path(first)
        with self.subTest("a new request that is refused leaves the closed receipt in place"):
            refused = self.refused(self.request("worker", agentId="codex", modelId="gpt-z"))
            self.assertIn("does not offer model", str(refused.detail))
            self.assertEqual(self.receipt(first)["requestId"], str(first.request_id))
            self.assertFalse((path.parent / "history").exists())
        with self.subTest("a launch ended between archiving the old receipt and creating its own"):
            role_launch_receipts._archive_receipt(path, closed)
            self.runtime.calls.clear()
            second = self.request("worker")
            self.assertEqual(self.dispatch(second)[1]["status"], "running")
            # R214 rule 1: fresh metadata precedes the unchanged retirement action.
            self.assertEqual(self.runtime.calls[0][1]["mode"], "metadata")
            self.assertEqual(self.runtime.calls[1], ("agent-archive", {"agentId": old_agent}))
            self.assertIsNotNone(self.runtime.agents[old_agent]["archivedAt"])
        with self.subTest("the newest archived receipt of this selection, and no other, is read"):
            newest = self.close_execution(second, "stopped")
            role_launch_receipts._archive_receipt(path, newest)
            other_selection = {
                "schema": SCHEMA,
                "requestId": str(uuid.uuid4()),
                "role": "reviewer",
                "selection": {**newest["selection"], "role": "reviewer"},
                "createdAt": "9999-01-01T00:00:00+00:00",
                "execution": {"kind": "paseo-agent", "agentId": "a-reviewer-agent"},
            }
            history = path.parent / "history"
            self.assertTrue(
                role_launch_receipts._create_receipt(
                    history / f"{other_selection['requestId']}.json", other_selection
                )
            )
            (history / "unreadable.json").write_text("{", encoding="utf-8")
            self.runtime.calls.clear()
            third = self.request("worker")
            self.assertEqual(self.dispatch(third)[1]["status"], "running")
            # R214 rule 1: ask fresh metadata, then retire exactly the prior holder.
            self.assertEqual(self.runtime.calls[0][1]["mode"], "metadata")
            self.assertEqual(
                self.runtime.calls[1],
                ("agent-archive", {"agentId": newest["execution"]["agentId"]}),
            )
        with self.subTest("an agent still to be archived survives a receipt moved to the history"):
            # A launch that lost against this closed receipt moved it; it never ran a call itself.
            rejected = self.receipt(third)
            rejected.update(status="rejected", execution={}, pendingArchiveAgentId=old_agent)
            role_launch_receipts._write_receipt(path, rejected)
            role_launch_receipts._archive_receipt(path, rejected)
            self.runtime.agents[old_agent]["archivedAt"] = None
            self.runtime.calls.clear()
            self.assertEqual(self.dispatch(self.request("worker"))[1]["status"], "running")
            # R214 rule 1: fresh metadata precedes the unchanged retirement action.
            self.assertEqual(self.runtime.calls[0][1]["mode"], "metadata")
            self.assertEqual(self.runtime.calls[1], ("agent-archive", {"agentId": old_agent}))
        with self.subTest("a taskless role and a first start archive nothing"):
            self.runtime.calls.clear()
            self.dispatch(self.request("architect"))
            self.dispatch(self.request("orchestrator"))
            self.assertNotIn("agent-archive", [call[0] for call in self.runtime.calls])

    def test_an_agent_that_cannot_be_opened_before_its_first_message_closes_the_launch(
        self,
    ) -> None:
        # The runtime was stopped between the creation and the first message.
        request = self.request("manager")
        self.runtime.fail("agent-create", "paseo_daemon_unreachable", after_effect=True)
        self.assertEqual(self.dispatch(request)[1]["status"], "unknown")
        lost = self.receipt(request)["agentId"]
        self.assertIn(lost, self.runtime.agents)
        # The repeat: the harness kept nothing of a session that never ran a turn.
        said = (
            f"Agent {lost} exists in the Paseo runtime without its first message, and its "
            "closed session cannot be opened again (no rollout found for thread id 0199)."
        )
        self.runtime.fail("agent-create", "paseo_agent_without_message_lost", said)

        status, public = self.dispatch(request)

        self.assertEqual((status, public["status"]), (502, "rejected"))
        self.assertEqual(
            public["detail"],
            "The agent of this launch never got its first message and the Paseo runtime cannot "
            "open its session again, so this launch is closed. Start the role again; that "
            f"launch archives the agent. {said}",
        )
        # Start is offered; a Retry or a Revive of this execution is not.
        self.assertEqual(
            (public["canStart"], public["canRetry"], public["canRevive"]), (True, False, False)
        )
        receipt = self.receipt(request)
        self.assertEqual(
            (receipt["pendingArchiveAgentId"], receipt["hostAgentExists"]), (lost, True)
        )
        self.assertNotIn("replayRequest", receipt)
        self.assertEqual(receipt["execution"], {})
        with self.subTest("the next Start archives the agent and creates its own"):
            self.runtime.calls.clear()
            again = self.request("manager")
            self.assertEqual(self.dispatch(again)[1]["status"], "running")
            # R214 rule 1: fresh metadata precedes the unchanged retirement action.
            self.assertEqual(self.runtime.calls[0][1]["mode"], "metadata")
            self.assertEqual(self.runtime.calls[1], ("agent-archive", {"agentId": lost}))
            self.assertIsNotNone(self.runtime.agents[lost]["archivedAt"])
            self.assertNotEqual(self.receipt(again)["agentId"], lost)
        with self.subTest("a taskless role is told to archive the agent by hand"):
            # A later start of a taskless role archives nothing, so the detail does not say it.
            taskless = self.request("architect")
            self.runtime.fail("agent-create", "paseo_daemon_unreachable", after_effect=True)
            self.assertEqual(self.dispatch(taskless)[1]["status"], "unknown")
            stranded = self.receipt(taskless)["agentId"]
            self.runtime.fail("agent-create", "paseo_agent_without_message_lost", said)
            status, public = self.dispatch(taskless)
            self.assertEqual(
                (status, public["status"], public["canStart"]), (502, "rejected", True)
            )
            self.assertEqual(
                public["detail"],
                "The agent of this launch never got its first message and the Paseo runtime "
                "cannot open its session again, so this launch is closed. Start the role "
                "again; a start of this role archives no agent, so archive agent "
                f"{stranded} in Paseo by hand. {said}",
            )
            self.runtime.calls.clear()
            self.assertEqual(self.dispatch(self.request("architect"))[1]["status"], "running")
            self.assertNotIn("agent-archive", [call[0] for call in self.runtime.calls])
            self.assertIsNone(self.runtime.agents[stranded]["archivedAt"])
        with self.subTest("a first message the runtime did not take stays retryable"):
            other = self.request("orchestrator")
            self.runtime.fail("agent-create", "paseo_first_message_undelivered")
            status, public = self.dispatch(other)
            self.assertEqual((status, public["status"], public["canRetry"]), (202, "unknown", True))
            self.assertNotIn("pendingArchiveAgentId", self.receipt(other))

    def lose_against(
        self, competitor: dict[str, Any], mine: Any, binding_first: bool = False
    ) -> Any:
        """Another process creates its receipt while this launch writes its binding file.

        With ``binding_first`` this launch has written the file before the other receipt appears.
        """

        place = role_launch_routes._place_message_binding_projection
        path = self.receipt_path(mine)

        def another_process_starts_first(*args: Any) -> bool:
            if binding_first:
                created = place(*args)
                self.assertTrue(role_launch_receipts._create_receipt(path, competitor))
                return created
            self.assertTrue(role_launch_receipts._create_receipt(path, competitor))
            return place(*args)

        return patch.object(
            role_launch_routes,
            "_place_message_binding_projection",
            side_effect=another_process_starts_first,
        )

    def competitor(self, request_id: uuid.UUID, status: str) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "requestId": str(request_id),
            "role": "manager",
            "status": status,
            "requestDigest": "the digest of another override",
            "execution": {},
        }

    def test_a_launch_that_loses_takes_back_the_binding_file_it_created(self) -> None:
        for status in ("starting", "rejected"):
            with self.subTest("another request wins", status=status):
                mine = self.request("manager")
                with self.lose_against(self.competitor(uuid.uuid4(), status), mine):
                    self.assertEqual(self.refused(mine).status_code, 409)
                self.assertNotIn(str(mine.request_id), self.binding_files())
                # The artifact the loser wrote is its own, at the path of its own request id; it
                # is left in place (no execution names it, and no other request can reach it).
                own = Path(self.artifact(mine)["path"])
                self.assertIn(str(mine.request_id), own.name)
                self.assertEqual(own.read_text(encoding="utf-8"), self.prompt)
                self.receipt_path(mine).unlink(missing_ok=True)
        with self.subTest("what stands at the address cannot be read: the file stays"):
            # Nothing proves that no receipt names the file, so the loser does not remove it.
            mine = self.request("manager")
            place = role_launch_routes._place_message_binding_projection

            def something_unreadable_appears(*args: Any) -> bool:
                created = place(*args)
                self.receipt_path(mine).write_text("{", encoding="utf-8")
                return created

            with patch.object(
                role_launch_routes,
                "_place_message_binding_projection",
                side_effect=something_unreadable_appears,
            ):
                refused = self.refused(mine)
            self.assertIn("receipt is unreadable", str(refused.detail))
            self.assertIn(str(mine.request_id), self.binding_files())
            self.receipt_path(mine).unlink()
        with self.subTest("the refusal of the loser is another one than a conflict"):
            # Whatever refuses the loser, the rule is the same: its own file goes, a shared one stays.
            mine = self.request("manager")
            unreachable = HTTPException(status_code=503, detail="the host cannot be reached")
            with (
                self.lose_against(self.competitor(uuid.uuid4(), "starting"), mine),
                patch.object(
                    role_launch_routes,
                    "_reconcile_prior_execution",
                    side_effect=[None, unreachable],
                ) as reconcile,
                patch.object(role_start_execution, "_reconcile_prior_execution", reconcile),
            ):
                self.assertEqual(self.refused(mine).status_code, 503)
            self.assertNotIn(str(mine.request_id), self.binding_files())
            self.receipt_path(mine).unlink()

    def test_a_launch_that_loses_leaves_a_binding_file_that_is_not_its_own(self) -> None:
        with self.subTest("the same request wins in another process and this one converges"):
            mine = self.request("manager")
            winner = self.launch_that_stays_starting(self.request("manager", mine.request_id))
            saved = self.binding_bytes(mine)
            shared = Path(winner["handoverArtifact"]["canonicalPath"])
            written = shared.stat()
            self.receipt_path(mine).unlink()
            with self.lose_against(winner, mine):
                status, public = self.dispatch(mine)
            self.assertEqual((status, public["status"]), (200, "running"))
            self.assertEqual(public["execution"]["agentId"], winner["agentId"])
            self.assertEqual(self.binding_bytes(mine), saved)
            # Both processes compiled the same request, so the loser found the winner's artifact
            # and reused it: the file the winner's receipt names is the one written first.
            self.assertEqual(self.receipt(mine)["handoverArtifact"], winner["handoverArtifact"])
            self.assertEqual(shared.read_text(encoding="utf-8"), self.prompt)
            self.assertEqual(
                (shared.stat().st_ino, shared.stat().st_mtime_ns),
                (written.st_ino, written.st_mtime_ns),
            )
            self.close_execution(mine, "completed")
        with self.subTest("the winner has this request id and another override"):
            theirs = self.request("manager")
            winner = self.launch_that_stays_starting(theirs)
            saved = self.binding_bytes(theirs)
            self.receipt_path(theirs).unlink()
            mine = self.request("manager", theirs.request_id, agentId="codex", effortId="high")
            with self.lose_against(winner, mine):
                refused = self.refused(mine)
            self.assertIn("already bound to different", str(refused.detail))
            # The winner's receipt names this file; it is there, byte for byte.
            self.assertEqual(self.binding_bytes(theirs), saved)
            self.assertEqual(self.receipt(theirs), winner)
            # Finish this fixture's reserved predecessor before the next independent race.
            self.assertEqual(self.dispatch(theirs)[0], 200)
            self.free_seat_for("manager")
            self.receipt_path(theirs).unlink()
        with self.subTest("this launch wrote the file first and the winner's receipt names it"):
            mine = self.request("manager")
            with self.lose_against(
                self.competitor(mine.request_id, "starting"), mine, binding_first=True
            ):
                refused = self.refused(mine)
            self.assertIn("already bound to different", str(refused.detail))
            self.assertIn(str(mine.request_id), self.binding_files())
            unreachable = HTTPException(status_code=503, detail="the host cannot be reached")
            self.receipt_path(mine).unlink()
            again = self.request("manager", mine.request_id)
            with (
                self.lose_against(self.competitor(mine.request_id, "starting"), again),
                patch.object(
                    role_launch_routes,
                    "_reconcile_prior_execution",
                    side_effect=[None, unreachable],
                ) as reconcile,
                patch.object(role_start_execution, "_reconcile_prior_execution", reconcile),
            ):
                self.assertEqual(self.refused(again).status_code, 503)
            self.assertIn(str(mine.request_id), self.binding_files())

    def test_a_binding_file_is_this_launch_s_only_when_this_launch_created_it(self) -> None:
        with self.subTest("a file left by an earlier attempt of the request is not taken back"):
            mine = self.request("manager")
            ended = RuntimeError("the process ended before its receipt was created")
            with (
                patch.object(role_launch_routes, "_create_receipt", side_effect=ended),
                self.assertRaises(RuntimeError),
            ):
                self.dispatch(mine)
            saved = self.binding_bytes(mine)
            with self.lose_against(self.competitor(uuid.uuid4(), "starting"), mine):
                self.assertEqual(self.refused(mine).status_code, 409)
            self.assertEqual(self.binding_bytes(mine), saved)
        with self.subTest("the writer says whether it created the file"):
            request_id = uuid.uuid4()
            binding = {"requestId": str(request_id), "role": "manager"}
            reference = _message_binding_projection_reference(self.config, request_id, binding)
            place = role_launch_receipts._place_message_binding_projection
            self.assertIs(place(self.config, request_id, binding, reference), True)
            self.assertIs(place(self.config, request_id, binding, reference), False)
            # Another process writes the same file between this call's look and its own write.
            raced = uuid.uuid4()
            binding = {"requestId": str(raced), "role": "manager"}
            reference = _message_binding_projection_reference(self.config, raced, binding)
            real_link = role_launch_receipts.os.link

            def the_other_process_is_first(source: Any, target: Any, **options: Any) -> None:
                real_link(source, target, **options)
                raise FileExistsError(target)

            with patch.object(role_launch_receipts.os, "link", the_other_process_is_first):
                self.assertIs(place(self.config, raced, binding, reference), False)
            self.assertIs(place(self.config, raced, binding, reference), False)


class ReusedRequestIdTests(RepeatTestCase):
    def state(self) -> tuple[list[str], int, int, int]:
        files = sorted(path.as_posix() for path in self.root.rglob("*") if path.is_file())
        return files, self.compilations, len(self.runtime.calls), len(self.enclosures.start_calls)

    def test_the_id_of_an_archived_execution_is_refused_before_anything_is_prepared(self) -> None:
        first = self.request("worker")
        self.dispatch(first)
        self.close_execution(first, "completed")
        saved = self.binding_bytes(first)
        with self.subTest("a successor takes the seat by replacing its holder"):
            previous_agent = self.receipt(first)["agentId"]
            payload = self.request("worker").model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
            replacing = RoleDispatchRequest.model_validate(
                {**payload, "replacesAgentId": previous_agent}
            )
            self.assertEqual(self.dispatch(replacing)[1]["status"], "running")
            before = self.state()
            refused = self.refused(self.request("worker", first.request_id))
            self.assertEqual(refused.status_code, 409)
            self.assertIn(
                f"Request id {first.request_id} belongs to an archived execution",
                str(refused.detail),
            )
            self.assertEqual(self.state(), before)
        with self.subTest("no receipt is at the address"):
            newer = self.receipt_path(first)
            role_launch_receipts._archive_receipt(
                newer, {**json.loads(newer.read_text("utf-8")), "status": "completed"}
            )
            before = self.state()
            refused = self.refused(self.request("worker", first.request_id))
            self.assertIn("belongs to an archived execution", str(refused.detail))
            self.assertIn("start again under a new request id", str(refused.detail))
            self.assertEqual(self.state(), before)
        # The archived execution's binding file is untouched. A new request id
        # starts once the seat's holder is archived (rule 9).
        self.assertEqual(self.binding_bytes(first), saved)
        self.free_seat_for("worker")
        self.assertEqual(self.dispatch(self.request("worker"))[1]["status"], "running")
        with self.subTest("a link at the archived execution's name counts, wherever it leads"):
            linked = self.request("worker")
            history = self.receipt_path(first).parent / "history"
            (history / f"{linked.request_id}.json").symlink_to(history / "gone.json")
            before = self.state()
            refused = self.refused(linked)
            self.assertIn("belongs to an archived execution", str(refused.detail))
            self.assertEqual(self.state(), before)
        with self.subTest("a taskless role keeps no history"):
            architect = self.request("architect")
            self.dispatch(architect)
            self.assertEqual(self.dispatch(architect)[1]["status"], "running")

    def test_an_id_bound_to_another_selection_is_refused_before_an_enclosure_is_created(
        self,
    ) -> None:
        architect = self.request("architect")
        self.dispatch(architect)
        before = self.state()

        refused = self.refused(self.request("worker", architect.request_id))

        self.assertEqual(refused.status_code, 409)
        self.assertIn(
            f"Request id {architect.request_id} is already bound to another AR role selection "
            "(architect); nothing was prepared",
            str(refused.detail),
        )
        self.assertEqual(self.state(), before)
        self.assertEqual(self.enclosures.start_calls, [])
        self.assertFalse(self.enclosures.group.exists())

    def test_a_binding_file_that_does_not_record_the_selection_refuses_before_an_enclosure(
        self,
    ) -> None:
        # A leaf role: its preparation would create the enclosure.
        place: dict[str, Any] = {
            "text that is no JSON": lambda path: path.write_text("{", encoding="utf-8"),
            "bytes that are no UTF-8": lambda path: path.write_bytes(b"\xff\xfe{"),
            "a list": lambda path: path.write_text("[]", encoding="utf-8"),
            "an object without a selection": lambda path: path.write_text(
                '{"role": "worker"}', encoding="utf-8"
            ),
            "a selection that is no object": lambda path: path.write_text(
                '{"selection": "worker"}', encoding="utf-8"
            ),
            "a directory": lambda path: path.mkdir(),
        }
        self.binding_directory().mkdir(parents=True)
        for label, write in place.items():
            with self.subTest(label):
                request = self.request("worker")
                file = self.binding_directory() / f"{request.request_id}.json"
                write(file)
                before = self.state()

                refused = self.refused(request)

                self.assertEqual(refused.status_code, 409)
                self.assertEqual(
                    str(refused.detail),
                    f"Request id {request.request_id} already has a message-binding file that "
                    f"does not record this AR role selection ({file}); nothing was prepared for "
                    "this request. Start again under a new request id.",
                )
                self.assertEqual(self.state(), before)
                self.assertEqual(self.enclosures.start_calls, [])
                self.assertFalse(self.enclosures.group.exists())
        with self.subTest("the file of an earlier attempt of the same request refuses nothing"):
            request = self.request("worker")
            ended = RuntimeError("the process ended before its receipt was created")
            with (
                patch.object(role_launch_routes, "_install_initial_receipt", side_effect=ended),
                self.assertRaises(RuntimeError),
            ):
                self.dispatch(request)
            self.assertIn(str(request.request_id), self.binding_files())
            self.assertEqual(self.dispatch(request)[1]["status"], "running")


class RuntimeReplyTests(RepeatTestCase):
    def reply_with(self, change: Any) -> None:
        def changed(payload: dict[str, Any]) -> dict[str, Any]:
            created = launch.FakeRuntime._agent_create(self.runtime, payload)
            return change(json.loads(json.dumps(created)))

        self.runtime._agent_create = changed  # type: ignore[method-assign]

    def test_a_reply_that_does_not_name_the_minted_agent_and_the_server_is_no_answer(self) -> None:
        def another_agent(reply: dict[str, Any]) -> dict[str, Any]:
            reply["agent"]["id"] = str(uuid.uuid4())
            return reply

        def no_server(reply: dict[str, Any]) -> dict[str, Any]:
            del reply["serverId"]
            return reply

        for label, change in {"another agent id": another_agent, "no server id": no_server}.items():
            with self.subTest(label):
                self.reply_with(change)
                request = self.request("architect")
                status, public = self.dispatch(request)
                self.assertEqual((status, public["status"]), (202, "unknown"))
                self.assertIn("paseo_bridge_invalid_reply", public["detail"])
                self.assertEqual(self.receipt(request)["execution"], {})

    def test_the_execution_names_the_workspace_the_agent_is_in(self) -> None:
        request = self.request("manager")
        self.runtime.fail("agent-create", "paseo_bridge_timeout", after_effect=True)
        self.dispatch(request)
        agent_id = self.receipt(request)["agentId"]
        # The agent exists in a workspace that is no longer the one the folder opens.
        self.runtime.agents[agent_id]["workspaceId"] = "wks_of_the_first_attempt"

        status, public = self.dispatch(request)

        self.assertEqual((status, public["status"]), (200, "running"))
        self.assertEqual(public["execution"]["workspaceId"], "wks_of_the_first_attempt")
        self.assertNotIn("wks_of_the_first_attempt", self.runtime.workspaces.values())

    def test_the_folder_is_resolved_and_the_title_is_cut_at_the_runtime_s_limit(self) -> None:
        real = self.root / "the-real-projects-folder"
        real.mkdir()
        self.config.workspace_root.symlink_to(real, target_is_directory=True)
        long_id = "SPRINT-" + "X" * 300
        self.sprint = ResolvedTaskDocument(
            ref=self.sprint.ref,
            path=self.sprint.path,
            document=self.sprint.document.model_copy(update={"id": long_id}),
        )

        self.assertEqual(self.dispatch(self.request("orchestrator"))[0], 200)

        opened, created_empty, created = self.runtime.launch_calls()
        self.assertNotIn("prompt", created_empty[1])
        self.assertTrue(created[1]["skipToolServerWait"])
        # The runtime keys a workspace by the path text: a link and its target would be two.
        self.assertEqual(opened, ("workspace-open", {"cwd": real.as_posix()}))
        self.assertEqual(len(created[1]["title"]), 200)
        self.assertEqual(created[1]["title"], f"Orchestrator · {long_id}"[:200])
        context = self.context(self.config, self.request("orchestrator"))
        self.assertEqual(agent_title(context), created[1]["title"])

    def test_can_start_follows_whether_the_task_bound_execution_is_open(self) -> None:
        flags = {
            status: role_launch_receipts._public_execution({"role": "worker", "status": status})[
                "canStart"
            ]
            for status in (
                "starting",
                "running",
                "interrupted",
                "unknown",
                "completed",
                "failed",
                "stopped",
                "rejected",
            )
        }
        self.assertEqual(
            flags,
            {
                "starting": False,
                "running": False,
                "interrupted": False,
                "unknown": False,
                "completed": True,
                "failed": True,
                "stopped": True,
                "rejected": True,
            },
        )


class ServiceTierReplayTests(RepeatTestCase):
    def test_r71_repeat_keeps_first_profile_choices_after_the_host_role_changes(self) -> None:
        catalog = copy.deepcopy(launch.CATALOG)
        catalog["providers"][0]["modes"] = [{"id": "auto"}, {"id": "full-access"}]
        profile = {
            "id": "profile-one",
            "name": "worker",
            "provider": "codex",
            "model": "gpt-a",
            "modeId": "auto",
        }
        configured = {**launch.ROLE_DEFAULTS[0], "hostRole": {"profile": profile}}
        with (
            patch.object(self.runtime, "_catalog", return_value=catalog),
            patch.object(
                launch.role_launch_preparation,
                "_role_defaults",
                return_value=(configured, launch.ROLE_DEFAULTS[1]),
            ) as reads,
        ):
            request = self.request("worker")
            self.assertEqual(self.dispatch(request)[0], 200)
            first = self.receipt(request)
            profile.update(model="gpt-b", modeId="full-access")
            status, repeated = self.dispatch(request)
        self.assertEqual(reads.call_count, 1)
        self.assertEqual(status, 200)
        self.assertEqual(repeated["execution"]["agentId"], first["agentId"])
        self.assertEqual(
            (repeated["choices"]["model"]["value"], repeated["choices"]["mode"]["value"]),
            ("gpt-a", "auto"),
        )

    def test_r214_still_loading_model_catalog_passes_unknown_selection_to_paseo(self) -> None:
        # R214 rule 3 supersedes R71's still-loading refusal: an unanswered model
        # inventory is unknown, so both the original native default and a configured
        # model pass through to Paseo unchecked.
        catalog = {"providers": [{"id": "codex", "models": [], "listingError": "still loading"}]}
        for model in (None, "gpt-a"):
            with self.subTest(model=model):
                self.free_seat_for("worker")
                self.runtime.calls.clear()
                request = self.request("worker")
                with (
                    patch.object(self.runtime, "_catalog", return_value=catalog),
                    patch.object(
                        launch.role_launch_preparation,
                        "_role_defaults",
                        return_value=(
                            {"agent": "codex", "model": model, "effort": None, "role": "worker"},
                            ("codex",),
                        ),
                    ),
                ):
                    status, public = self.dispatch(request)
                self.assertEqual((status, public["status"]), (200, "running"))
                launches = self.runtime.launch_calls()
                self.assertEqual(
                    [command for command, _ in launches],
                    (["agent-archive"] if model is not None else [])
                    + ["workspace-open", "agent-create", "agent-create"],
                )
                created = launches[-1]
                self.assertEqual(created[1]["provider"], "codex")
                self.assertEqual(created[1].get("model"), model)
                self.assertEqual(public["execution"]["agentId"], created[1]["agentId"])
                self.assertEqual(
                    [
                        agent_id
                        for agent_id, row in self.runtime.agents.items()
                        if not row["archivedAt"]
                    ],
                    [created[1]["agentId"]],
                )

    def test_r71_old_override_digest_reconciles_without_an_empty_feature_map(self) -> None:
        request = self.request("worker", agentId="codex", modelId="gpt-a")
        self.assertEqual(self.dispatch(request)[0], 200)
        stored = self.receipt(request)
        stored["requestDigest"] = role_launch_receipts.digest(
            {
                "selection": selection_binding(request),
                "agentOverride": {"agentId": "codex", "modelId": "gpt-a"},
            }
        )
        role_launch_receipts._write_receipt(self.receipt_path(request), stored)
        status, public = self.dispatch(request)
        self.assertEqual((status, public["execution"]["agentId"]), (200, stored["agentId"]))

    def test_r71_options_and_result_read_neither_collect_nor_remove_evidence(self) -> None:
        request = self.request("worker")
        self.assertEqual(self.dispatch(request)[0], 200)
        stored = self.receipt(request)
        local = Path(stored["workspace"]["taskReportAccessRoot"])
        local.mkdir(parents=True, exist_ok=True)
        (local / "uncollectable-link").symlink_to(self.root)
        with patch.object(
            role_launch_receipts,
            "collect_execution_reports",
            side_effect=AssertionError("read called collector"),
        ):
            self.refresh(request)
            options = role_launch_routes._role_launch_options_endpoint(
                self.config,
                RoleLauncherOptionsRequest.model_validate(
                    {"role": "worker", **launch.ROLE_REFS["worker"]}
                ),
            )
            self.assertEqual(options.status_code, 200)
        self.assertTrue((local / "uncollectable-link").is_symlink())

    def test_success_preserves_requested_and_observed_tier_and_old_calls_replay_unchanged(
        self,
    ) -> None:
        catalog = copy.deepcopy(launch.CATALOG)
        catalog["providers"][0]["models"][0]["serviceTiers"] = [
            {"id": "default", "label": "Normal"},
            {"id": "priority", "label": "Fast"},
        ]
        catalog["providers"][0]["models"][0]["features"] = [
            {
                "id": "service_tier",
                "type": "select",
                "label": "Speed",
                "value": "default",
                "options": catalog["providers"][0]["models"][0]["serviceTiers"],
            }
        ]
        for tier in [None, "fast"]:
            with (
                self.subTest(tier=tier),
                patch.object(self.runtime, "_catalog", return_value=catalog),
                patch.object(
                    launch.role_launch_preparation,
                    "_role_defaults",
                    return_value=(
                        {**launch.ROLE_DEFAULTS[0], "serviceTier": tier},
                        launch.ROLE_DEFAULTS[1],
                    ),
                ),
            ):
                request = self.request("architect")
                self.runtime.fail("agent-create", "paseo_bridge_timeout")
                self.assertEqual(self.dispatch(request)[1]["status"], "unknown")
                saved = copy.deepcopy(self.receipt(request))
                expected = {"service_tier": "priority"} if tier else None
                self.assertEqual(saved["replayRequest"]["agent"].get("featureValues"), expected)
                with patch.object(
                    launch.role_launch_preparation,
                    "_role_defaults",
                    side_effect=AssertionError("Replay must not resolve changed defaults"),
                ):
                    status, public = self.dispatch(request)
                self.assertEqual(status, 200)
                self.assertEqual(
                    {
                        key: value
                        for key, value in public["sessionOptions"].items()
                        if key in {"model", "effort", "serviceTier"}
                    },
                    {
                        "model": "gpt-a",
                        "effort": "low",
                        **({"serviceTier": "priority"} if tier else {}),
                    },
                )
                if tier:
                    self.assertEqual(self.receipt(request)["agent"]["serviceTier"], "priority")
                self.assertEqual(self.runtime.launch_calls()[-1][1].get("featureValues"), expected)
                self.assertEqual(self.receipt(request)["agentId"], saved["agentId"])


if __name__ == "__main__":
    unittest.main()
