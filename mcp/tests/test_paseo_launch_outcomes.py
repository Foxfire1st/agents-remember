"""The launch's outcomes, refusals under a repeat and reply checks, against the fake bridge."""

from __future__ import annotations

import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from agents_remember.application.agent_binding import TOOL_SERVER_NAME, AgentBinding
from agents_remember.cli import (
    paseo_launch,
    role_launch_liveness,
    role_launch_receipts,
    role_launch_routes,
)
from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.paseo_status import AgentReading
from agents_remember.cli.role_retire import retire_native_seat
from agents_remember.cli.role_retirement_receipt import (
    Retirement,
    hold_retirement,
    settle_retirement,
)
from agents_remember.controlplane.held_store_layout import HeldMessage, hold_message, store_path_for
from agents_remember.kernel import source_digest
from agents_remember.kernel.harnesses import HARNESS_IDS
from agents_remember.mcp.seat import place
from agents_remember.models.role_launcher import RoleDispatchRequest
from agents_remember.models.structural.agent import RetireChildRequest
from agents_remember.serving.paseo.paseo_harness_homes import HOME_CATALOG
from agents_remember.tasks import write_task_doc
from agents_remember.tasks.document import SubTaskRef
from fastapi import HTTPException
from paseo_role_tools_test_support import OTHER_MASTER
from test_paseo_launch import (
    ANTIGRAVITY_CATALOG,
    CATALOG,
    LEAF_REF,
    MASTER_REF,
    NO_ANSWER_CODES,
    PaseoLaunchTestCase,
)
from test_paseo_role_tools import RoleToolsTestCase, binding
from test_paseo_status import REPLIED, StatusTestCase

# Every agent id the product names: the role settings' built-in ones, those of the host's catalog
# of harness homes, which adds Hermes and OpenCode, and Antigravity's ACP route, the provider a
# role is sent to in place of Antigravity's native plug-in (``paseo_launch``).
PRODUCT_PROVIDERS = tuple(dict.fromkeys((*HARNESS_IDS, *HOME_CATALOG, "antigravity-acp")))


def _offered(provider: str, takes_tool_servers: bool) -> dict[str, Any]:
    """The runtime's row of ``provider``: the fixture's own where it has one, with this report."""

    rows = {row["id"]: row for row in CATALOG["providers"]}
    row = rows.get(provider, {"id": provider, "label": provider, "models": [], "modes": []})
    return {**row, "acceptsToolServers": takes_tool_servers}


def _as_sent(definition: dict[str, Any]) -> bytes:
    """The definition's bytes in the bridge's input (``paseo_bridge.bridge_call``)."""

    return json.dumps(definition, ensure_ascii=False).encode("utf-8")


def _socket_named_by(definition: dict[str, Any]) -> str:
    """The socket a forwarder started from ``definition`` joins, named as the forwarder names it.

    ``--seat`` and ``--config`` give the seat's part, the package of the forwarder's own file
    gives the build's (``mcp/seat/forwarder.py``, ``Seat.locate``).
    """

    forwarder, *arguments = definition["args"][2:]
    options = dict(zip(arguments[0::2], arguments[1::2], strict=True))
    digest = source_digest.runtime_source_digest(Path(forwarder).parents[2])
    assert digest is not None, forwarder
    folder = place.folder_candidates(os.getuid())[0]
    return place.socket_path(folder, options["--seat"], options["--config"], digest)


class LaunchOutcomeTests(PaseoLaunchTestCase):
    def test_each_answer_of_the_runtime_is_written_to_the_receipt(self) -> None:
        with self.subTest("created: what the runtime applied is recorded"):
            request = self.request("architect", agentId="eve")
            status, public = self.dispatch(request)
            created = self.runtime.launch_calls()[-1][1]
            self.assertEqual((status, public["status"]), (200, "running"))
            self.assertNotIn("model", created)
            self.assertNotIn("thinkingOptionId", created)
            self.assertEqual(self.receipt(request)["agent"], {"id": "eve", "model": "eve-default"})
            # The runtime reports that this provider takes no tool servers: the definition is
            # left out, the receipt says so, and note and artifact line are sent all the same.
            self.assertNotIn("mcpServers", created)
            self.assertEqual(
                self.receipt(request)["toolServer"],
                {
                    "name": "agents-remember-task",
                    "applied": False,
                    "detail": "tool server not applied: not supported by provider",
                },
            )
            self.assertEqual(created["systemPrompt"], self.receipt(request)["recoveryNote"])
            self.assertEqual(created["prompt"], self.first_message(request))
            self.assertEqual(
                (public["canStart"], public["canRetry"], public["canRevive"]), (True, False, False)
            )

        refusals: dict[str, tuple[str, str, int]] = {
            "the creation is refused": ("agent-create", "Provider codex is not configured", 2),
            "the workspace is refused": ("workspace-open", "Directory not found: /gone", 1),
        }
        for label, (command, message, calls) in refusals.items():
            with self.subTest(label):
                self.runtime.calls.clear()
                self.runtime.fail(command, "paseo_call_failed", message)
                request = self.request("orchestrator", uuid.uuid4())
                status, public = self.dispatch(request)
                receipt = self.receipt(request)
                self.assertEqual((status, public["status"]), (502, "rejected"))
                self.assertIn(message, public["detail"])
                self.assertEqual(len(self.runtime.launch_calls()), calls)
                self.assertEqual(str(uuid.UUID(receipt["agentId"])), receipt["agentId"])
                self.assertNotIn(receipt["agentId"], self.runtime.agents)
                self.assertIs(receipt["hostAgentExists"], False)
                self.assertEqual((receipt["execution"], public["execution"]), ({}, {}))
                self.assertNotIn("replayRequest", receipt)
                self.assertEqual((public["canStart"], public["canRetry"]), (True, False))

        with self.subTest("a workspace of another folder is not used"):
            self.runtime.calls.clear()
            self.runtime.opened_directory = (self.root / "elsewhere").as_posix()
            status, public = self.dispatch(self.request("architect"))
            self.runtime.opened_directory = None
            self.assertEqual((status, public["status"]), (502, "rejected"))
            self.assertEqual([call[0] for call in self.runtime.launch_calls()], ["workspace-open"])

        with self.subTest("an agent that exists although its creation reported an error"):
            self.runtime.creation_error = "the first prompt was not accepted"
            request = self.request("architect")
            status, public = self.dispatch(request)
            self.assertEqual((status, public["status"]), (200, "running"))
            self.assertIn("the first prompt was not accepted", public["warning"])
            self.assertIn(self.receipt(request)["agentId"], self.runtime.agents)

    def test_a_pi_seat_warns_that_the_users_registered_server_may_be_loaded(self) -> None:
        """A start that carries the product's other server says the registration is not needed."""

        pi = {
            "id": "pi",
            "label": "Pi",
            "modes": [],
            "models": [
                {
                    "id": "pi-a",
                    "label": "Pi A",
                    "features": [],
                    "serviceTiers": [],
                    "efforts": [{"id": "low", "label": "Low"}],
                }
            ],
            "acceptsToolServers": True,
        }
        self.replace(
            self.runtime,
            "_catalog",
            return_value={**CATALOG, "providers": [*CATALOG["providers"], pi]},
        )
        request = self.request("architect", agentId="pi", modelId="pi-a")
        status, public = self.dispatch(request)

        self.assertEqual((status, public["status"]), (200, "running"))
        self.assertIn("registered in your harness configuration", public["warning"])
        self.assertIn("may also load", public["warning"])
        self.assertIs(public["secondCopyLoaded"], True)
        self.assertIn("Remove the registration.", self.receipt(request)["warning"])
        self.assertIs(self.receipt(request)["secondCopyLoaded"], True)

    def test_a_seat_without_a_task_server_does_not_claim_a_loaded_registration(self) -> None:
        request = self.request("architect", agentId="eve")
        status, public = self.dispatch(request)

        self.assertEqual((status, public["status"]), (200, "running"))
        self.assertIs(public.get("secondCopyLoaded"), False)
        self.assertNotIn("registered in your harness configuration", public.get("warning") or "")

    def test_a_launch_without_a_usable_answer_stays_retryable(self) -> None:
        no_answers = [("agent-create", code) for code in NO_ANSWER_CODES]
        for command, code in [*no_answers, ("workspace-open", "paseo_daemon_unreachable")]:
            with self.subTest("no usable answer", command=command, code=code):
                self.runtime.fail(command, code)
                request = self.request("architect", agentId="codex", modelId="gpt-a")
                status, public = self.dispatch(request)
                receipt = self.receipt(request)
                self.assertEqual((status, public["status"]), (202, "unknown"))
                self.assertIn(code, public["detail"])
                self.assertEqual(receipt["replayRequest"]["agent"]["agentId"], receipt["agentId"])
                self.assertEqual(
                    receipt["replayRequest"]["agent"]["prompt"], self.first_message(request)
                )
                self.assertNotIn("hostAgentExists", receipt)
                self.assertEqual((public["canStart"], public["canRetry"]), (False, True))
                self.assertEqual(
                    public["retryPayload"],
                    {
                        "role": "architect",
                        "agentOverride": {"agentId": "codex", "modelId": "gpt-a"},
                    },
                )

    def test_a_300_000_byte_first_message_launches_as_data(self) -> None:
        filler = "Rollenauftrag für den Worker · 役割 — "
        self.prompt = filler * (300_000 // len(filler.encode("utf-8")))
        self.prompt += "x" * (300_000 - len(self.prompt.encode("utf-8")))
        self.assertEqual(len(self.prompt.encode("utf-8")), 300_000)
        request = self.request("worker")
        self.runtime.fail("agent-create", "paseo_bridge_timeout")

        self.assertEqual(self.dispatch(request)[0], 202)
        receipt = self.receipt(request)
        self.assertEqual(receipt["replayRequest"]["agent"]["prompt"], self.first_message(request))
        self.assertEqual(receipt["handoverArtifact"]["bytes"], 300_000)
        self.assertEqual(
            Path(receipt["handoverArtifact"]["path"]).read_bytes(), self.prompt.encode("utf-8")
        )
        status, public = self.dispatch(request)

        self.assertEqual((status, public["status"]), (200, "running"))
        first, retry_create, retry_send = (
            call[1] for call in self.runtime.calls if call[0] == "agent-create"
        )
        self.assertNotIn("prompt", first)
        self.assertEqual(retry_create, first)
        self.assertEqual(retry_send["prompt"], self.first_message(request))
        self.assertTrue(retry_send["skipToolServerWait"])


class SeatToolServerTests(PaseoLaunchTestCase):
    """What a launch hands the host as the seat's tool server: one forwarder definition."""

    def test_each_provider_that_takes_a_tool_server_gets_the_one_forwarder_the_others_none(
        self,
    ) -> None:
        """Only the runtime's report decides; the definition names no provider.

        Each provider the product names is launched under both reports. Where it takes tool
        servers, it gets the launching build's forwarder for its seat, and without the seat's own
        ids that definition is one text for all of them. Where it takes none, it gets none.
        """

        without_seat: dict[str, str] = {}
        for takes in (True, False):
            offered = [_offered(provider, takes) for provider in PRODUCT_PROVIDERS]
            for provider in PRODUCT_PROVIDERS:
                with (
                    self.subTest(provider, takes_tool_servers=takes),
                    patch.object(
                        self.runtime, "_catalog", return_value={**CATALOG, "providers": offered}
                    ),
                ):
                    request = self.request("architect", agentId=provider)
                    self.assertEqual(self.dispatch(request)[1]["status"], "running")
                    created = self.runtime.launch_calls()[-1][1]
                    self.assertEqual(created["provider"], provider)
                    if not takes:
                        self.assertNotIn("mcpServers", created)
                        self.assertEqual(
                            self.receipt(request)["toolServer"]["detail"],
                            "tool server not applied: not supported by provider",
                        )
                        continue
                    definition, note = self.given_to_agent(request, created["agentId"], {})
                    self.assertEqual(created["mcpServers"], {TOOL_SERVER_NAME: definition})
                    self.assert_applied_is_recorded(request, definition, note)
                    text = _as_sent(definition).decode("utf-8")
                    for own in (created["agentId"], str(request.request_id)):
                        text = text.replace(own, "<the seat's own>")
                    without_seat[provider] = text
        self.assertEqual(list(without_seat), list(PRODUCT_PROVIDERS))
        self.assertEqual(len(set(without_seat.values())), 1, without_seat)

    def test_a_repeat_and_an_adoption_hand_the_host_the_first_definition_so_one_server_serves(
        self,
    ) -> None:
        """A seat keeps the definition it was created with, and with it its one server.

        A forwarder names its server's socket from its definition alone (``_socket_named_by``),
        so forwarders of equal definitions join one server: real processes show that for a
        launch's own definition started for two threads
        (``test_the_definition_starts_this_builds_tool_server_which_reports_source_and_binding``
        in ``test_paseo_tool_server_start.py``) and for twenty threads
        (``test_seat_forwarder_processes.py``). Here the definitions are shown equal. After the
        launching build and a carried variable changed, a repeat whose first answer was lost and
        the adoption of the agent the runtime made although its answer was lost send the host the
        first definition byte for byte, and a repeat of the running seat sends none. The
        definition the changed build makes for the seat names another socket: a rewrite would put
        the seat's next threads on a second server.
        """

        later = self.root / "build-2" / "src" / "agents_remember"
        for build, text in ((self.source, "one"), (later, "two")):
            (build / "mcp" / "seat").mkdir(parents=True, exist_ok=True)
            (build / "mcp" / "seat" / "forwarder.py").write_text(f"# build {text}\n")
        for label, runtime_acted in (
            ("a repeat whose first answer was lost", False),
            ("an adoption of the agent the runtime made", True),
        ):
            with self.subTest(label):
                request = self.request("architect")
                self.runtime.fail(
                    "agent-create", "paseo_bridge_timeout", after_effect=runtime_acted
                )
                self.assertEqual(self.dispatch(request)[0], 202)
                first = self.runtime.launch_calls()[-1][1]["mcpServers"][TOOL_SERVER_NAME]
                agent_id = self.receipt(request)["agentId"]
                self.assertIs(agent_id in self.runtime.agents, runtime_acted)
                with (
                    patch.object(paseo_launch, "launching_source_root", return_value=later),
                    patch.dict(os.environ, {"TMUX_TMPDIR": (self.root / "tmux").as_posix()}),
                ):
                    self.assertEqual(self.dispatch(request)[1]["status"], "running")
                    command, sent = self.runtime.launch_calls()[-1]
                    calls = len(self.runtime.calls)
                    self.assertEqual(self.dispatch(request)[1]["status"], "running")
                    made_now = paseo_launch.tool_server_definition(
                        self.config.config_path,
                        AgentBinding(
                            agent_id,
                            "architect",
                            str(request.request_id),
                            first["env"]["AR_REPORT_PATH"],
                        ),
                    )
                self.assertEqual((command, sent["agentId"]), ("agent-create", agent_id))
                repeated = sent["mcpServers"][TOOL_SERVER_NAME]
                self.assertEqual(_as_sent(repeated), _as_sent(first))
                self.assertEqual(_socket_named_by(repeated), _socket_named_by(first))
                self.assertEqual([name for name, _ in self.runtime.calls[calls:]], ["agent-state"])
                self.assertNotEqual(_socket_named_by(made_now), _socket_named_by(first))


class RepeatAndConflictTests(PaseoLaunchTestCase):
    def test_native_antigravity_retry_only_reconciles_an_existing_agent(self) -> None:
        self.replace(self.runtime, "_catalog", return_value=ANTIGRAVITY_CATALOG)
        for saved_status, role, host_has_agent in (
            ("starting", "architect", False),
            ("unknown", "worker", False),
            ("unknown", "reviewer", True),
        ):
            with self.subTest(saved_status=saved_status, host_has_agent=host_has_agent):
                request = self.request(role, agentId="antigravity-acp")
                self.runtime.fail(
                    "agent-create", "paseo_bridge_timeout", after_effect=host_has_agent
                )
                self.assertEqual(self.dispatch(request)[0], 202)
                saved = self.receipt(request)
                # Use the receipt the normal path produced, with the provider selection an
                # earlier build could admit. Keep the minted id and first message.
                native = self.request(role, request.request_id, agentId="antigravity")
                saved["requestDigest"] = role_launch_receipts._request_digest(native, native)
                saved["requestedAgentOverride"] = {"agentId": "antigravity"}
                saved["status"] = saved_status
                saved["agent"]["id"] = "antigravity"
                saved["replayRequest"]["agent"]["provider"] = "antigravity"
                role_launch_receipts._write_receipt(self.receipt_path(request), saved)
                agent_id = saved["agentId"]
                if host_has_agent:
                    self.runtime.agents[agent_id]["provider"] = "antigravity"
                retry_payload = {
                    **self.runtime.launch_calls()[-1][1],
                    "provider": "antigravity",
                    "prompt": saved["replayRequest"]["agent"]["prompt"],
                }
                agents_before = set(self.runtime.agents)

                status, public = self.dispatch(native)

                expected = (200, "running") if host_has_agent else (409, "rejected")
                self.assertEqual((status, public["status"]), expected)
                self.assertEqual(set(self.runtime.agents), agents_before)
                command, payload = self.runtime.launch_calls()[-1]
                self.assertEqual(command, "agent-create")
                self.assertEqual(
                    {key: value for key, value in payload.items() if key != "existingOnly"},
                    retry_payload,
                )
                result = self.receipt(native)
                for key in ("agentId", "requestId", "requestDigest", "parentAgentId"):
                    self.assertEqual(result.get(key), saved.get(key))
                if host_has_agent:
                    self.assertEqual(public["execution"]["agentId"], agent_id)
                else:
                    self.assertIn("Choose antigravity-acp to start this role.", public["detail"])
                    self.assertIs(result["hostAgentExists"], False)
                    self.assertFalse(public["canRetry"])
                    acp = self.request(role, agentId="antigravity-acp")
                    self.assertEqual(self.dispatch(acp)[0], 200)

    def test_antigravity_acp_retry_replays_the_exact_launch(self) -> None:
        self.replace(self.runtime, "_catalog", return_value=ANTIGRAVITY_CATALOG)
        request = self.request("worker", agentId="antigravity-acp")
        self.runtime.fail("agent-create", "paseo_bridge_timeout")
        self.assertEqual(self.dispatch(request)[0], 202)
        first = self.runtime.launch_calls()[-1][1]
        self.assertEqual(first["provider"], "antigravity-acp")
        self.assertEqual(set(first["mcpServers"]), {"agents-remember-task"})
        self.assertNotIn("existingOnly", first)

        self.assertEqual(self.dispatch(request)[0], 200)

        retry_create, retry_send = self.runtime.launch_calls()[-2:]
        self.assertEqual(retry_create, ("agent-create", first))
        self.assertEqual(
            retry_send,
            (
                "agent-create",
                {**first, "prompt": self.first_message(request), "skipToolServerWait": True},
            ),
        )
        self.assertEqual(list(self.runtime.agents), [first["agentId"]])

    def test_a_repeated_request_converges_on_the_same_agent(self) -> None:
        with self.subTest("the answer was lost after the agent was created"):
            request = self.request("worker")
            self.runtime.fail("agent-create", "paseo_bridge_timeout", after_effect=True)
            self.assertEqual(self.dispatch(request)[1]["status"], "unknown")
            agent_id = self.receipt(request)["agentId"]
            self.assertEqual(list(self.runtime.agents), [agent_id])

            status, public = self.dispatch(request)

            self.assertEqual((status, public["status"]), (200, "running"))
            self.assertEqual(public["execution"]["agentId"], agent_id)
            self.assertEqual(list(self.runtime.agents), [agent_id])
            first, retry_create, retry_send = (
                call[1] for call in self.runtime.calls if call[0] == "agent-create"
            )
            self.assertEqual(retry_create, first)
            self.assertEqual(retry_send["agentId"], agent_id)
            self.assertTrue(retry_send["skipToolServerWait"])
            self.assertEqual(len(self.enclosures.start_calls), 1)
            # A resolved request is answered by a refresh of its execution: a read, no launch.
            launches = len(self.runtime.launch_calls())
            status, again = self.dispatch(request)
            self.assertEqual((status, again["status"]), (200, "running"))
            self.assertEqual(again["execution"], public["execution"])
            self.assertEqual(self.runtime.calls[-1], ("agent-state", {"agentId": agent_id}))
            self.assertEqual(len(self.runtime.launch_calls()), launches)
        with self.subTest("the process ended between the receipt and the call"):
            request = self.request("architect")
            crash = RuntimeError("the backend process ended here")
            with (
                patch.object(role_launch_receipts, "run_launch_call", side_effect=crash),
                self.assertRaises(RuntimeError),
            ):
                self.dispatch(request)
            saved = self.receipt(request)
            self.assertEqual(saved["status"], "starting")
            self.assertNotIn(saved["agentId"], self.runtime.agents)
            self.assertTrue(role_launch_receipts._public_execution(saved)["canRetry"])

            status, public = self.dispatch(request)

            self.assertEqual((status, public["status"]), (200, "running"))
            self.assertEqual(public["execution"]["agentId"], saved["agentId"])
            self.assertEqual(len(self.runtime.agents), 2)

    def test_a_conflicting_or_second_request_is_refused_and_nothing_changes(self) -> None:
        running = self.request("worker")
        unresolved = self.request("manager")
        self.dispatch(running)
        self.runtime.fail("agent-create", "paseo_daemon_unreachable")
        self.dispatch(unresolved)
        # The receipt already says what the agent is doing, so a further refresh changes nothing.
        self.assertEqual(self.refresh(running)["status"], "running")
        files = self.receipt_files()
        saved = {path: (self.root / path).read_bytes() for path in files}
        calls = len(self.runtime.calls)
        refused: dict[str, tuple[Any, str]] = {
            "same request id, another override": (
                self.request("worker", running.request_id, agentId="codex", effortId="high"),
                "already bound to different AR task or agent-selection content",
            ),
            "same request id, another selection": (
                self.request("reviewer", running.request_id),
                f"Request id {running.request_id} is already bound to another AR role selection "
                "(worker); nothing was prepared for this request.",
            ),
            "new request id while the execution runs": (
                self.request("worker"),
                f"held by agent {self.receipt(running)['agentId']}",
            ),
            "new request id while the execution is unresolved": (
                self.request("manager"),
                f"open execution (request {unresolved.request_id}, status unknown)",
            ),
        }
        for label, (request, reason) in refused.items():
            with self.subTest(label):
                error = self.refused(request)
                self.assertEqual(error.status_code, 409)
                self.assertIn(reason, str(error.detail))
        self.assertEqual(self.receipt_files(), files)
        self.assertEqual({path: (self.root / path).read_bytes() for path in files}, saved)
        # R214 rule 1: each new start asks fresh metadata even when its seat is held.
        # The holder is only read; no archive or create call accompanies the refusal.
        metadata = ("catalog", {"cwd": self.config.workspace_root.as_posix(), "mode": "metadata"})
        self.assertEqual(
            self.runtime.calls[calls:],
            [metadata, ("agent-state", {"agentId": self.receipt(running)["agentId"]}), metadata],
        )
        self.assertEqual(len(self.runtime.agents), 1)

    def test_a_new_start_on_a_closed_leaf_execution_is_refused_naming_the_holder(
        self,
    ) -> None:
        # Rule 9: a leaf seat is held by its agent until that agent is archived, even
        # when its execution closed. A new request id is refused naming the holder; a
        # repeat with the holder's own request id reconciles it.
        previous = self.request("worker")
        self.dispatch(previous)
        for status in ("completed", "failed", "stopped"):
            with self.subTest(status):
                # One seat keeps one agent: clear the previous close's error marks so
                # each status closes the same holder from a clean turn.
                self.agent_of(previous).update(lastError=None, attentionReason=None)
                closed = self.close_execution(previous, status)
                old_agent = closed["execution"]["agentId"]
                successor = self.request("worker")
                self.runtime.calls.clear()
                error = self.refused(successor)
                self.assertEqual(error.status_code, 409)
                self.assertIn(f"held by agent {old_agent}", str(error.detail))
                # A start by hand from the launcher follows the same rule, and the
                # refusal offers the replacing start on this line.
                self.assertIn("replacesAgentId naming it", str(error.detail))
                # R214 rule 1 adds fresh metadata before the holder read; the receipt
                # is kept and no archive or creation happens.
                self.assertEqual(
                    [call[0] for call in self.runtime.calls], ["catalog", "agent-state"]
                )
                self.assertEqual(self.runtime.calls[0][1]["mode"], "metadata")
                self.assertEqual(self.runtime.calls[1][1], {"agentId": old_agent})
                self.assertIsNone(self.runtime.agents[old_agent]["archivedAt"])
                self.assertEqual(self.receipt(successor)["requestId"], str(previous.request_id))
                self.assertEqual(self.receipt(successor)["status"], status)
                # The holder's own request id still reconciles it.
                self.assertEqual(self.dispatch(previous)[1]["status"], status)
        with self.subTest("the holder cannot be read"):
            old_agent = self.close_execution(previous, "completed")["execution"]["agentId"]
            successor = self.request("worker")
            self.runtime.fail("agent-state", "paseo_daemon_unreachable")
            self.runtime.calls.clear()
            # The endpoint answers host-unreachable; nothing was started or archived.
            status_code, public = self.dispatch(successor)
            self.assertEqual(status_code, 409)
            self.assertTrue(public["hostUnreachable"])
            self.assertIn(old_agent, public["detail"])
            self.assertIsNone(self.runtime.agents[old_agent]["archivedAt"])
        with self.subTest("a rejected execution left no agent to archive"):
            self.runtime.fail("agent-create", "paseo_call_failed", "refused")
            rejected = self.request("orchestrator")
            self.assertEqual(self.dispatch(rejected)[1]["status"], "rejected")
            self.runtime.calls.clear()
            self.assertEqual(self.dispatch(self.request("orchestrator"))[1]["status"], "running")
            # R214 rule 1: a new start asks fresh metadata before creating.
            self.assertEqual(
                [call[0] for call in self.runtime.calls],
                ["catalog", "workspace-open", "agent-create", "agent-create"],
            )
            self.assertEqual(self.runtime.calls[0][1]["mode"], "metadata")

    def test_a_replacing_start_retires_the_holder_and_starts_in_one_call(self) -> None:
        # Rule 9: a start that names the holder retires it first, in the same call,
        # by rule 8. The successor's handover names the earlier report paths.
        previous = self.request("worker")
        self.dispatch(previous)
        old_agent = self.receipt(previous)["agentId"]
        self.agent_of(previous).update(status="idle")
        payload = self.request("worker").model_dump(mode="json", by_alias=True, exclude_none=True)
        replacing = RoleDispatchRequest.model_validate({**payload, "replacesAgentId": old_agent})
        self.runtime.calls.clear()

        status_code, public = self.dispatch(replacing)

        self.assertEqual((status_code, public["status"]), (200, "running"))
        new_agent = public["execution"]["agentId"]
        self.assertNotEqual(new_agent, old_agent)
        # The holder was retired first, in the same call.
        self.assertIsNotNone(self.runtime.agents[old_agent]["archivedAt"])
        self.assertIsNone(self.runtime.agents[new_agent]["archivedAt"])
        # R214 rule 1 adds the fresh metadata question before the same retirement sequence.
        self.assertEqual(
            [call[0] for call in self.runtime.calls],
            [
                "catalog",
                "agent-state",
                "agent-archive",
                "workspace-open",
                "agent-create",
                "agent-create",
            ],
        )
        self.assertEqual(self.runtime.calls[0][1]["mode"], "metadata")
        self.assertEqual(self.runtime.calls[2][1], {"agentId": old_agent})
        receipt = self.receipt(replacing)
        self.assertEqual(receipt["predecessorReports"]["requestId"], str(previous.request_id))
        artifact = receipt["handoverArtifact"]
        text = Path(artifact.get("canonicalPath") or artifact["path"]).read_text(encoding="utf-8")
        self.assertIn(f"Successor start: this seat replaces agent {old_agent}", text)
        self.assertIn("its earlier report paths are", text)
        self.assertIn("Take over from what is written there.", text)
        # The archived predecessor receipt carries the replacement record (rule 8).
        history = self.receipt_path(previous).parent / "history"
        archived = json.loads((history / f"{previous.request_id}.json").read_text(encoding="utf-8"))
        self.assertIn("replaced by a new start", archived["retiredBy"]["reason"])
        self.assertEqual(archived["replaceAuthorizedBy"], "the launcher")

    def test_a_replacing_start_refuses_a_running_holder_without_the_word(self) -> None:
        # Rule 8, as in retirement: a holder in a turn is replaced only with the
        # word that its turn may be interrupted. The refusal leaves everything intact.
        previous = self.request("worker")
        self.dispatch(previous)
        old_agent = self.receipt(previous)["agentId"]
        self.runtime.agents[old_agent].update(status="running")
        payload = self.request("worker").model_dump(mode="json", by_alias=True, exclude_none=True)
        replacing = RoleDispatchRequest.model_validate({**payload, "replacesAgentId": old_agent})
        self.runtime.calls.clear()

        error = self.refused(replacing)

        self.assertEqual(error.status_code, 409)
        self.assertIn(f"Agent {old_agent} is in a turn", str(error.detail))
        self.assertIsNone(self.runtime.agents[old_agent]["archivedAt"])
        current = self.receipt(replacing)
        self.assertNotIn("retiredBy", current)
        self.assertNotIn("replaceAuthorizedBy", current)
        # With the word, the same replacement retires then starts once.
        interrupt_payload = self.request("worker").model_dump(
            mode="json", by_alias=True, exclude_none=True
        )
        interrupting = RoleDispatchRequest.model_validate(
            {
                **interrupt_payload,
                "replacesAgentId": old_agent,
                "replacesInterruptTurn": True,
            }
        )
        status_code, public = self.dispatch(interrupting)
        self.assertEqual((status_code, public["status"]), (200, "running"))
        self.assertIsNotNone(self.runtime.agents[old_agent]["archivedAt"])

    def test_a_task_bound_receipt_is_created_exclusively(self) -> None:
        with self.subTest("of many simultaneous creations exactly one succeeds"):
            path = self.root / "race" / "worker-selection.json"
            receipts = [{"schema": "ar-role-execution/v1", "requestId": str(n)} for n in range(24)]
            with ThreadPoolExecutor(max_workers=24) as pool:
                created = list(
                    pool.map(
                        lambda receipt: role_launch_receipts._create_receipt(path, receipt),
                        receipts,
                    )
                )
            self.assertEqual(created.count(True), 1)
            winner = receipts[created.index(True)]
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), winner)
            self.assertEqual(
                {entry.name for entry in path.parent.iterdir()}, {path.name, f"{path.name}.lock"}
            )
        # The other process's receipt is still open, or already closed, when this launch loses.
        losing = {
            "starting": "still in flight (request {theirs}, status starting)",
            "rejected": "started at the same moment",
        }
        for status, reason in losing.items():
            with self.subTest("the launch that loses is refused and calls nothing", status=status):
                mine = self.request("worker")
                theirs = self.request("worker")
                path = self.receipt_path(mine)
                competitor = {
                    "schema": "ar-role-execution/v1",
                    "requestId": str(theirs.request_id),
                    "role": "worker",
                    "status": status,
                    "execution": {},
                }
                write_binding = role_launch_routes._place_message_binding_projection

                def another_process_starts_first(
                    *args: Any,
                    path: Path = path,
                    competitor: dict[str, Any] = competitor,
                    write_binding: Any = write_binding,
                ) -> bool:
                    # This launch has found no receipt; the other process creates its own now.
                    self.assertTrue(role_launch_receipts._create_receipt(path, competitor))
                    return write_binding(*args)

                with patch.object(
                    role_launch_routes,
                    "_place_message_binding_projection",
                    side_effect=another_process_starts_first,
                ):
                    error = self.refused(mine)
                self.assertEqual(error.status_code, 409)
                self.assertIn(reason.format(theirs=theirs.request_id), str(error.detail))
                self.assertEqual(self.runtime.launch_calls(), [])
                history = path.parent / "history" / f"{theirs.request_id}.json"
                kept = path if status == "starting" else history
                self.assertEqual(json.loads(kept.read_text(encoding="utf-8")), competitor)
                kept.unlink()


class HostRetirementTests(StatusTestCase):
    def test_refresh_records_discovery_of_externally_archived_and_gone_seats(self) -> None:
        for role, state in (
            ("manager", "archived"),
            ("investigator", "archived"),
            ("investigator", "gone"),
        ):
            with self.subTest(role=role, state=state):
                request = self.launched(role, status="idle", lastTurn=REPLIED)
                receipt = self.receipt(request)
                agent_id = receipt["agentId"]
                folder = receipt["workspace"]["path"]
                held = hold_message(
                    folder, agent_id, HeldMessage("Sender", "sender", "Waiting", "busy")
                )
                if state == "archived":
                    self.runtime.agents[agent_id]["archivedAt"] = "2026-10-02T01:00:00Z"
                else:
                    del self.runtime.agents[agent_id]

                discovered_after = datetime.now(UTC)
                self.assertEqual(self.refresh(request)["status"], "stopped")
                discovered_before = datetime.now(UTC)

                after = self.receipt(request)
                self.assertEqual(after["retiredBy"]["caller"], "host")
                self.assertEqual(after["retiredBy"]["reason"], "host archive")
                at = datetime.fromisoformat(after["retiredBy"]["at"])
                self.assertLessEqual(discovered_after, at)
                self.assertLessEqual(at, discovered_before)
                self.assertEqual(self.commands(), ["agent-state"])
                self.assertEqual(after["heldWaiting"], 0)
                self.assertEqual(
                    [line["messageId"] for line in after["heldMessageLines"]],
                    [held["heldMessageId"]],
                )
                self.assertFalse(store_path_for(folder, agent_id).exists())
                self.assertEqual(
                    [row["id"] for row in after["heldStoreClosures"]["0"]["waitingMessages"]],
                    [held["heldMessageId"]],
                )

    def test_refresh_defers_to_a_pending_retirement_then_preserves_its_detail(self) -> None:
        request = self.launched("manager", status="idle", lastTurn=REPLIED)
        path = self.receipt_path(request)
        stale = self.receipt(request)
        intent = Retirement("architect agent", "architect-id", "finished", "Explicit retirement.")
        held = hold_retirement(path, stale, intent)
        self.runtime.agents[stale["agentId"]]["archivedAt"] = "2026-10-02T01:00:00Z"

        self.refresh(request)
        self.assertEqual(self.receipt(request)["retireIntent"], held.receipt["retireIntent"])
        self.assertNotIn("retiredBy", self.receipt(request))

        self.assertEqual(settle_retirement(path, stale, intent).state, "recorded")
        settled = self.saved(request)
        reply = role_launch_liveness.apply_execution_reading(
            path, stale, AgentReading(lifecycle="idle", last_turn="replied", final_text="Earlier.")
        )
        self.assertEqual((reply["status"], reply["detail"]), ("stopped", intent.detail))
        self.assertEqual(self.saved(request), settled)
        self.assertEqual(
            self.receipt(request)["retiredBy"]["at"], held.receipt["retireIntent"]["at"]
        )


class ReplacementRetirementTests(RoleToolsTestCase):
    def setUp(self) -> None:
        super().setUp()
        master = self.master.document.model_copy(
            update={"subTasks": [SubTaskRef(number="01_LEAF", name="Leaf", file="01_leaf.json")]}
        )
        write_task_doc(self.master.path.parent, master)

    def test_leaf_replacement_uses_manager_scope_instead_of_starter(self) -> None:
        holder = self.start(binding("manager"), "worker")["agentId"]
        self.runtime.agents[holder]["status"] = "idle"
        request = self.request("worker")
        path = self.receipt_path(request)
        before = path.read_bytes()
        calls = len(self.runtime.calls)
        foreign = binding("manager", master_ref=OTHER_MASTER)
        public = self.start(foreign, "worker", replaces_agent_id=holder)
        self.refusal(public, "selection-outside-callers-scope")
        self.assertIn(OTHER_MASTER.key, public["detail"])
        self.assertIn(MASTER_REF.key, public["detail"])
        self.assertEqual(self.runtime.calls[calls:], [])
        self.assertFalse(self.runtime.agents[holder]["archivedAt"])
        self.assertEqual(path.read_bytes(), before)

        outsider = StartingAgent(str(uuid.uuid4()), "manager", "Other", master_ref=OTHER_MASTER)

        with self.assertRaises(HTTPException) as refused:
            role_launch_liveness._reconcile_prior_execution(
                self.config,
                path,
                request,
                "replacement",
                role_launch_liveness._Replacement(outsider, replaces_agent_id=holder),
            )

        self.assertEqual(refused.exception.status_code, 409)
        self.assertIn(OTHER_MASTER.key, str(refused.exception.detail))
        self.assertIn(LEAF_REF.path, str(refused.exception.detail))
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(self.runtime.agents[holder]["archivedAt"])
        answer = self.start(binding("manager"), "worker", replaces_agent_id=holder)
        self.assertTrue(answer["ok"], answer)
        self.assertTrue(self.runtime.agents[holder]["archivedAt"])
        self.assertNotEqual(answer["agentId"], holder)

    def test_replacement_retries_archive_before_retiring_the_predecessor(self) -> None:
        previous, agent_id = self.started("manager", status="idle", lastTurn=REPLIED)
        prior = self.receipt(previous)
        folder = prior["workspace"]["path"]
        held = hold_message(folder, agent_id, HeldMessage("Sender", "sender", "Waiting", "busy"))
        successor = self.request("manager")
        self.runtime.fail("agent-archive", "paseo_archive_refused", "Archive refused while live.")

        _, failed = self.dispatch(successor)

        history = self.receipt_path(previous).parent / "history" / f"{previous.request_id}.json"
        pending = json.loads(history.read_text())
        self.assertNotIn("retiredBy", pending)
        self.assertEqual(pending["retireIntent"]["replacementRequestId"], str(successor.request_id))
        self.assertIn(str(successor.request_id), pending["retireIntent"]["reason"])
        self.assertFalse(self.runtime.agents[agent_id]["archivedAt"])
        saved_store = json.loads(store_path_for(folder, agent_id).read_text())
        self.assertEqual([item["id"] for item in saved_store["messages"]], [held["heldMessageId"]])
        self.assertTrue(failed["canRetry"])
        self.assertEqual(len(self.runtime.agents), 1)
        self.assertEqual(self.receipt(successor)["pendingArchiveAgentId"], agent_id)
        successor_agent = self.receipt(successor)["agentId"]

        self.assertEqual(self.dispatch(successor)[0], 200)

        settled = json.loads(history.read_text())
        self.assertTrue(self.runtime.agents[agent_id]["archivedAt"])
        self.assertEqual(self.receipt(successor)["agentId"], successor_agent)
        self.assertNotIn("pendingArchiveAgentId", self.receipt(successor))
        self.assertIn(str(successor.request_id), settled["retiredBy"]["reason"])
        self.assertNotIn("retireIntent", settled)
        self.assertEqual(
            [line["messageId"] for line in settled["heldMessageLines"]], [held["heldMessageId"]]
        )
        self.assertEqual(settled["heldWaiting"], 0)
        final_bytes = history.read_bytes()
        self.assertEqual(self.dispatch(successor)[0], 200)
        self.assertEqual(history.read_bytes(), final_bytes)

    def test_manager_replacement_preserves_its_worker_for_the_successor(self) -> None:
        manager = self.start(self.architect, "manager")
        worker = self.start(binding("manager", manager["agentId"]), "worker")
        manager_id, worker_id = manager["agentId"], worker["agentId"]
        self.runtime.agents[manager_id].update(status="idle", lastTurn=REPLIED)
        self.runtime.agents[worker_id]["status"] = "idle"
        manager_request = self.request("manager")
        prior = self.receipt(manager_request)
        held = hold_message(
            prior["workspace"]["path"],
            manager_id,
            HeldMessage("Sender", "sender", "Waiting", "busy"),
        )

        successor = self.start(self.architect, "manager")

        self.assertTrue(successor["ok"], successor)
        self.assertTrue(self.runtime.agents[manager_id]["archivedAt"])
        self.assertFalse(self.runtime.agents[worker_id]["archivedAt"])
        worker_receipt = self.receipt(self.request("worker"))
        self.assertEqual(worker_receipt["parentAgentId"], manager_id)
        history = (
            self.receipt_path(manager_request).parent / "history" / f"{prior['requestId']}.json"
        )
        recorded = json.loads(history.read_text())
        self.assertIn(successor["requestId"], recorded["retiredBy"]["reason"])
        self.assertEqual(
            [line["messageId"] for line in recorded["heldMessageLines"]], [held["heldMessageId"]]
        )
        self.assertEqual(recorded["heldWaiting"], 0)
        result = retire_native_seat(
            self.config,
            RetireChildRequest(worker_id, "worker", "finished", task_document_ref=LEAF_REF),
            environment=binding("manager", successor["agentId"]).environment(),
        )
        self.assertEqual(result["status"], "retired")

    def test_replacing_a_closed_manager_waits_for_its_explicit_retirement(self) -> None:
        request, agent_id = self.started("manager", status="idle", lastTurn=REPLIED)
        self.refresh(request)
        receipt = self.receipt(request)
        path = self.receipt_path(request)
        intent = Retirement("architect agent", "architect-id", "finished", "Explicit retirement.")
        hold_retirement(path, receipt, intent)
        saved = self.saved(request)

        with self.assertRaises(HTTPException) as refused:
            self.dispatch(self.request("manager"))

        self.assertEqual(refused.exception.status_code, 409)
        self.assertIn("unfinished retirement", str(refused.exception.detail))
        self.assertFalse(self.runtime.agents[agent_id]["archivedAt"])
        self.assertEqual(self.saved(request)[0], saved[0])

    def test_replacement_attributes_an_archived_orchestrator(self) -> None:
        previous, agent_id = self.started("orchestrator")
        self.runtime.agents[agent_id]["archivedAt"] = "2026-10-02T01:00:00Z"
        successor = self.request("orchestrator")

        self.assertEqual(self.dispatch(successor)[0], 200)

        history = self.receipt_path(previous).parent / "history" / f"{previous.request_id}.json"
        retired = json.loads(history.read_text())["retiredBy"]
        self.assertEqual(retired["caller"], "the launcher")
        self.assertIn(str(successor.request_id), retired["reason"])

    def test_replacement_preserves_a_retired_or_rejected_predecessor(self) -> None:
        previous = self.launched("manager", status="idle", lastTurn=REPLIED)
        receipt = self.receipt(previous)
        self.runtime.agents[receipt["agentId"]]["archivedAt"] = "2026-10-02T01:00:00Z"
        self.refresh(previous)
        self.runtime.fail("agent-create", "paseo_call_failed", "refused")
        rejected = self.request("orchestrator")
        self.assertEqual(self.dispatch(rejected)[1]["status"], "rejected")

        for prior in (previous, rejected):
            with self.subTest(role=prior.role):
                path = self.receipt_path(prior)
                before = path.read_bytes()
                self.assertEqual(self.dispatch(self.request(prior.role))[0], 200)
                history = path.parent / "history" / f"{prior.request_id}.json"
                self.assertEqual(history.read_bytes(), before)
