"""The tool-server definition of a launch, started for real over stdio as a harness starts it.

The definition's command is the forwarder; the server it starts for the seat answers. The test
runs the command through the test tree's launcher, which replaces the user's socket folder, gives
the seat's server a short idle time and gives the forwarder the hang guard as its time to reach a
server, so a slow start is waited for and does not end in the forwarder's fallback.
"""

from __future__ import annotations

import asyncio
import json
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from agents_remember.application.agent_binding import TOOL_SERVER_NAME, AgentBinding
from agents_remember.cli import paseo_launch
from agents_remember.cli.paseo_launch import launching_source_root, tool_server_definition
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS
from mcp.client.stdio import stdio_client
from mcp.types import TextContent
from seat_forwarder_support import (
    FORWARDER,
    SeatWorld,
    Thread,
    alive,
    in_private_folder,
    settings_payload,
)
from test_paseo_launch import PaseoLaunchTestCase

from mcp import ClientSession, StdioServerParameters

START_TIMEOUT_SECONDS = 120
MEASURE_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "measure-ar-server-start.py"


# What a harness that passes its own environment on could hand the tool server: another source
# tree, a seat identity, and task references of some other launch.
INHERITED = {
    "PYTHONPATH": "/another/ar/checkout/mcp/src",
    "AR_SPAWN_ROLE": "worker",
    "AR_HOSTED_SESSION_ID": "seat-of-another-launch",
    "AR_MASTER_REF": '{"repository":"sandbox-app","path":"other-master/task.json"}',
    "AR_TASK_REF": '{"repository":"sandbox-app","path":"other-master/01_other-leaf.json"}',
}
# Files an agent could leave in its working directory: a package named like the build's, and a
# module named like one the tool server imports. Loaded, either would end the server at once.
DECOYS = {
    "agents_remember/__init__.py": "raise SystemExit('the decoy package was loaded')\n",
    "agents_remember/mcp/__init__.py": "",
    "agents_remember/mcp/__main__.py": "raise SystemExit('the decoy module was run')\n",
    "json.py": "raise SystemExit('the loose json.py was loaded')\n",
}


def _started_with(pid: int) -> dict[str, str]:
    """The environment the process ``pid`` was started with."""

    return dict(
        entry.split("=", 1)
        for entry in Path(f"/proc/{pid}/environ").read_text().split("\0")
        if "=" in entry
    )


async def _server_info(
    definition: dict[str, Any], cwd: Path
) -> tuple[dict[str, Any], str | None, dict[str, str]]:
    """The server's ``server_info`` answer, the instructions it stated when it was opened, and
    the environment the serving process was started with.

    The environment is read while this session still holds the server. Once the session is
    closed the server ends after its idle time, and its environment can no longer be read.
    """

    # A harness adds the definition's environment to its own and starts the command in the
    # agent's working directory.
    server = StdioServerParameters(
        command=definition["command"],
        args=definition["args"],
        env={**os.environ, **INHERITED, **definition["env"]},
        cwd=cwd,
    )
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
        opened = await session.initialize()
        result = await session.call_tool("server_info", {})
        (content,) = result.content
        assert isinstance(content, TextContent)
        info = json.loads(content.text)
        environment = _started_with(info["serving"]["pid"])
    return info, opened.instructions, environment


class ToolServerStartTests(unittest.TestCase):
    def test_the_definition_starts_this_builds_tool_server_which_reports_source_and_binding(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            for folder in ("coordination", "projects", "settings"):
                (root / folder).mkdir()
            for name, text in DECOYS.items():
                decoy = root / "projects" / name
                decoy.parent.mkdir(parents=True, exist_ok=True)
                decoy.write_text(text, encoding="utf-8")
            settings = root / "settings" / "agents-remember-settings.json"
            settings.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "coordinationRoot": (root / "coordination").as_posix(),
                        "workspaceRoot": (root / "projects").as_posix(),
                        "repositories": {},
                        "dashboard": {"autoStart": False},
                    }
                ),
                encoding="utf-8",
            )
            binding = AgentBinding(
                agent_id="f3c1a2b4-5d6e-4f70-8a91-b2c3d4e5f607",
                role="orchestrator",
                request_id="0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
                report_path=(root / "projects" / "report.md").as_posix(),
                sprint_ref=TaskDocumentRef(repository="sandbox-app", path="sbx-sprint/task.json"),
            )
            world = SeatWorld()
            self.addCleanup(world.close)
            carried = {"XDG_STATE_HOME": (root / "state").as_posix(), "GIT_OPTIONAL_LOCKS": "0"}
            with patch.dict(os.environ, carried):
                definition = tool_server_definition(settings, binding)
            started = in_private_folder(
                definition,
                world.launcher,
                world.folder,
                *world.entry_with_idle(definition["args"][2], 1.0),
                "--test-total-seconds",
                str(HANG_GUARD_SECONDS),
            )

            # The host starts the definition it keeps for each thread of the seat; a repeated
            # launch and an adoption hand it that same definition, byte for byte
            # (``test_paseo_launch_outcomes.py``). Two threads started from it at once are served
            # by one process.
            async def two_threads() -> list[tuple[dict[str, Any], str | None, dict[str, str]]]:
                return list(
                    await asyncio.gather(
                        *(_server_info(started, root / "projects") for _ in range(2))
                    )
                )

            (info, instructions, environment), (other, _, _) = asyncio.run(
                asyncio.wait_for(two_threads(), timeout=START_TIMEOUT_SECONDS)
            )
            server = world.note_server(info["serving"]["pid"])
            world.wait_gone(server, "the seat's server to end after its idle time")

        self.assertTrue(info["ok"])
        # The harness sees a stdio server; the seat's one server answers behind the forwarder.
        # It was started detached, with the definition's variables as a launch carries them.
        self.assertEqual((info["transport"], info["serving"]["way"]), ("stdio", "seat server"))
        self.assertEqual(other["serving"]["pid"], server, "both threads have the one server")
        self.assertEqual({name: environment.get(name) for name in carried}, carried)
        self.assertEqual(environment["PYTHONPATH"], definition["env"]["PYTHONPATH"])
        self.assertFalse(alive(server))
        # The server that answers is this build's, although its working directory holds a package
        # and a module of the same names: same source tree, the settings it was given. Its
        # binding is the launch's alone, with nothing of what it inherited.
        self.assertEqual(info["servingBuild"]["packageRoot"], launching_source_root().as_posix())
        self.assertEqual(info["configPath"], settings.as_posix())
        self.assertEqual(info["coordinationRoot"], (root / "coordination").as_posix())
        # It states who it is when a harness opens it, in the spelling of the agent's assignment.
        self.assertEqual(
            instructions,
            "This server is agents-remember-task: the Agents Remember tool server of the AR "
            "build that launched this agent, and the one to use for this assignment.",
        )
        # It says under which name its agent was given it; ``server`` is the package's name.
        self.assertEqual(
            (info["server"], info["toolServer"]), ("agents-remember", "agents-remember-task")
        )
        self.assertEqual(
            info["agentBinding"],
            {
                "agentId": binding.agent_id,
                "role": "orchestrator",
                "requestId": binding.request_id,
                "reportPath": binding.report_path,
                "sprintDocumentRef": {"repository": "sandbox-app", "path": "sbx-sprint/task.json"},
            },
        )

    def test_the_start_measurement_counts_a_sample_only_on_the_route_it_observed(self) -> None:
        script: dict[str, Any] = runpy.run_path(str(MEASURE_SCRIPT))
        measure = script["measure"]
        runs: dict[str, dict[str, Any]] = {}
        for case in ("shared", "fallback"):
            world = SeatWorld()
            self.addCleanup(world.close)
            if case == "fallback":
                world.folder.chmod(0o750)  # open to other users: every thread falls back
            command = world.command(
                "seat-a",
                *world.entry_with_idle(FORWARDER, 1.0),
                "--test-total-seconds",
                str(HANG_GUARD_SECONDS),
            )
            launch = {
                "seat_launch": lambda *_arguments, command=command, world=world: (
                    command,
                    world.environment(),
                ),
                "seat_server_pids": lambda _seat, world=world: world.seat_servers(),
            }
            with patch.dict(measure.__globals__, launch):
                runs[case] = measure(
                    world.settings, script["SeatBinding"]("seat-a", {}), "forwarder"
                )
            for pid in runs[case]["seat_server_pids"]:
                world.wait_gone(world.note_server(pid), "the measured seat's server to end")

        # Each thread fell back to a server of its own: its two tool lists answered in time, and
        # the sample is not one of the shared route.
        fallback = runs["fallback"]
        self.assertEqual(fallback["seat_server_pids"], [])
        errors = fallback.get("route_errors") or []
        self.assertTrue(errors, "a sample without the seat's server counted for the shared route")
        self.assertEqual([thread["way"] for thread in fallback["threads_served"]], ["fallback"] * 2)
        self.assertTrue(errors[0].startswith("thread 1 is served by 'fallback' ("), errors)
        self.assertIn("the seat's servers are [], its threads were served by", errors[-1])
        self.assertIsNone(script["servers_ended"]([]), "no observed server is no ended server")
        # Both threads forward to the seat's one server: the sample counts.
        shared = runs["shared"]
        (server,) = shared["seat_server_pids"]
        self.assertEqual(shared["route_errors"], [])
        self.assertEqual(
            [
                (thread["way"], thread["serving_pid"], thread["runs_forwarder"])
                for thread in shared["threads_served"]
            ],
            [("seat server", server, True)] * 2,
        )


class RepeatAndAdoptionServingTests(PaseoLaunchTestCase):
    """The launch route on the fake host, with this build's own source: its definitions run."""

    def test_a_repeat_and_an_adoption_of_a_served_seat_leave_its_one_serving_process(
        self,
    ) -> None:
        """L14-R1: a repeated launch or an adoption of a seat that is being served
        does not rewrite its definition and leaves one serving process, observed by its number.

        A thread started from the definition the host was handed first is served by the seat's
        server. Then the launching build and a carried variable change, and the launch is
        repeated after its first answer was lost, or the agent the host made although that answer
        was lost is adopted. A second thread is started from the definition the host is handed
        then: the same process serves it, and the seat has that one server. A rewritten
        definition would name the changed build's forwarder, which serves no seat.
        """

        build = launching_source_root()
        self.replace(paseo_launch, "launching_source_root", return_value=build)
        later = self.root / "build-2" / "src" / "agents_remember"
        (later / "mcp" / "seat").mkdir(parents=True)
        (later / "mcp" / "seat" / "forwarder.py").write_text("# another build\n")
        # The launch's settings file, with what a tool server reads besides the host's block.
        settings = json.loads(self.config.config_path.read_text(encoding="utf-8"))
        self.config.config_path.write_text(
            json.dumps({**settings_payload(self.root), **settings}), encoding="utf-8"
        )
        (self.root / "ar-coordination").mkdir()
        (self.root / "workspace" / "repo-a").mkdir(parents=True)

        for label, runtime_acted in (
            ("a repeat whose first answer was lost", False),
            ("an adoption of the agent the host made", True),
        ):
            with self.subTest(label):
                world = SeatWorld()
                self.addCleanup(world.close)

                def thread(definition: dict[str, Any], world: SeatWorld = world) -> Thread:
                    started = in_private_folder(
                        definition,
                        world.launcher,
                        world.folder,
                        *world.entry_with_idle(definition["args"][2], 1.0),
                        "--test-total-seconds",
                        str(HANG_GUARD_SECONDS),
                    )
                    environment = {"PATH": os.environ.get("PATH", ""), **started["env"]}
                    one = Thread([started["command"], *started["args"]], environment)
                    world.threads.append(one)
                    one.open()
                    return one

                request = self.request("architect")
                self.runtime.fail(
                    "agent-create", "paseo_bridge_timeout", after_effect=runtime_acted
                )
                self.assertEqual(self.dispatch(request)[0], 202)
                first = self.runtime.launch_calls()[-1][1]["mcpServers"][TOOL_SERVER_NAME]
                self.assertEqual(first["args"][2], (build / "mcp/seat/forwarder.py").as_posix())
                self.assertIs(
                    self.receipt(request)["agentId"] in self.runtime.agents, runtime_acted
                )
                served = thread(first).server_info()["serving"]
                self.assertEqual(served["way"], "seat server")
                world.note_server(served["pid"])

                with (
                    patch.object(paseo_launch, "launching_source_root", return_value=later),
                    patch.dict(os.environ, {"TMUX_TMPDIR": (self.root / "tmux").as_posix()}),
                ):
                    self.assertEqual(self.dispatch(request)[1]["status"], "running")
                command, sent = self.runtime.launch_calls()[-1]
                self.assertEqual(command, "agent-create")
                handed = sent["mcpServers"][TOOL_SERVER_NAME]
                again = thread(handed).server_info()["serving"]

                self.assertEqual((again["way"], again["pid"]), ("seat server", served["pid"]))
                self.assertEqual(world.seat_servers(), [served["pid"]])
                for one in world.threads:
                    one.close()
                world.wait_gone(served["pid"], "the seat's one server to end after its idle time")


if __name__ == "__main__":
    unittest.main()
