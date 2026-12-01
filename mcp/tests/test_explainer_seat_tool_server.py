"""The tool server an explainer seat's provenance names, for a seat the host already held.

A record written before a thread runs names a plan, ``plannedServing``. An adopted seat keeps the
definition it was created with, so its record takes the command from the seat's own creation
provenance; without one the plan is ``unknown`` and the command this call asked for stands apart as
``requestedCommand``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from agents_remember.canvas.explainer_paths import INSTRUCTIONS_DIRECTORY, SEAT_PROVENANCE_FILE
from agents_remember.cli import explainer_seat_launch as seat_launch
from agents_remember.cli import paseo_explainer_host as host_module
from agents_remember.cli.paseo_bridge import PaseoBridgeFailure
from agents_remember.cli.paseo_launch import forwarder_file
from canvas_host_test_support import REPO, TASK
from explainer_host_test_support import CAPSULE, _host, _workspace


def test_an_adopted_seat_records_the_tool_server_its_creation_recorded_and_no_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host keeps the definition it created a seat with and reports none of it.

    An adopted seat's provenance therefore names the command of its own creation record: the
    forwarder of a seat of this design, the plain server of a seat from before it. Without such a
    record the plan is unknown, and this call's command stands beside it under its own name.
    """

    def bridge(_config, command, _payload):
        if command == "workspace-open":
            return {"workspace": {"id": "w1"}}
        if command == "agent-create":
            raise PaseoBridgeFailure("agent_id_conflict", "this agent id already exists")
        return {"agent": {"id": "agent-1", "provider": "claude", "workspaceId": "w1"}}

    monkeypatch.setattr(host_module, "bridge_call", bridge)
    monkeypatch.setattr(seat_launch, "qualified_launch", lambda _config, _repo: ("claude", {}))
    plain = ["/usr/bin/python3", "-P", "-m", "agents_remember.mcp", "--config", "/s.json"]
    forwarded = ["/usr/bin/python3", "-I", "-S", "/b/agents_remember/mcp/seat/forwarder.py"]
    created = {
        "a seat from before this design": ({"command": plain, "pythonpath": ""}, "own server"),
        "a seat of this design": (
            {"plannedServing": "seat server", "command": forwarded},
            "seat server",
        ),
        "a command of something else": ({"command": ["/usr/bin/other-server"]}, "unknown"),
    }
    for case, (tool_server, planned) in created.items():
        workspace = _workspace(tmp_path / case)
        record = workspace / INSTRUCTIONS_DIRECTORY / SEAT_PROVENANCE_FILE
        record.parent.mkdir()
        record.write_text(json.dumps({"agentId": "agent-1", "toolServer": tool_server}))

        provenance = _host(tmp_path / case, bridge=bridge).create_seat(
            agent_id="agent-1",
            workspace=workspace,
            title="t",
            capsule=CAPSULE,
            labels={"ar.capability": "review-explainer", "ar.repository": REPO, "ar.task": TASK},
        )

        held = provenance["toolServer"]
        assert provenance["adopted"] is True, case
        # The command the seat was created with, not the one this call asked for.
        assert held.get("command") == tool_server["command"], case
        assert held["plannedServing"] == planned, case
        assert ("plannedServingReason" in held) == (planned == "unknown"), case
        assert "requestedCommand" not in held, case

    # No record of the seat's creation: nothing names the command the host holds.
    provenance = _host(tmp_path / "none", bridge=bridge).create_seat(
        agent_id="agent-1",
        workspace=_workspace(tmp_path / "none"),
        title="t",
        capsule=CAPSULE,
        labels={"ar.capability": "review-explainer", "ar.repository": REPO, "ar.task": TASK},
    )
    held = provenance["toolServer"]
    assert held["plannedServing"] == "unknown"
    assert "no provenance of the seat's creation" in held["plannedServingReason"]
    assert "command" not in held
    assert held["requestedCommand"][1:4] == ["-I", "-S", forwarder_file().as_posix()]


@pytest.mark.parametrize("first", ["cancel", "resume"])
def test_a_seat_held_after_a_cancel_or_resume_keeps_its_creations_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """A fresh host that cancels or resumes a seat first keeps only that state of it in memory.

    That state holds no tool server. The seat's creation record on disk still names the command
    the host holds, so the adoption that follows returns and writes that command and its plan,
    not ``unknown`` with this call's command.
    """

    calls: list[str] = []

    def bridge(_config, command, _payload, **_options):
        calls.append(command)
        if command == "workspace-open":
            return {"workspace": {"id": "w1"}}
        if command == "agent-create":
            raise PaseoBridgeFailure("agent_id_conflict", "this agent id already exists")
        agent = {"id": "agent-1", "provider": "claude", "workspaceId": "w1", "status": "idle"}
        return {
            "agent": agent,
            **({"resume": {"resumed": True}} if command == "agent-resume" else {}),
        }

    monkeypatch.setattr(host_module, "bridge_call", bridge)
    monkeypatch.setattr(seat_launch, "qualified_launch", lambda _config, _repo: ("claude", {}))
    plain = ["/usr/bin/python3", "-P", "-m", "agents_remember.mcp", "--config", "/s.json"]
    workspace = _workspace(tmp_path)
    record = workspace / INSTRUCTIONS_DIRECTORY / SEAT_PROVENANCE_FILE
    record.parent.mkdir()
    record.write_text(json.dumps({"agentId": "agent-1", "toolServer": {"command": plain}}))
    host = _host(tmp_path, bridge=bridge)

    if first == "cancel":
        host.cancel("agent-1", request_id="r1")
    else:
        host.resume("agent-1")
    provenance = host.create_seat(
        agent_id="agent-1",
        workspace=workspace,
        title="t",
        capsule=CAPSULE,
        labels={"ar.capability": "review-explainer", "ar.repository": REPO, "ar.task": TASK},
    )

    assert calls[0] == f"agent-{first}" and "agent-create" in calls
    assert provenance["adopted"] is True
    persisted = json.loads(record.read_text())["toolServer"]
    for held in (provenance["toolServer"], persisted):
        assert held["command"] == plain
        assert held["plannedServing"] == "own server"
        assert "plannedServingReason" not in held
        assert "requestedCommand" not in held
