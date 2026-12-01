"""Live-host evidence: the packaged plugin's turn read and the bridge's cancel, on the pinned host.

The host-free tests fake the host's answers. This lane runs the build's own Paseo release with the
packaged plugin loaded and seats that run real model turns (Haiku 5.5), so it shows what the
fakes cannot: that the turn the plugin reads through `timeline.refetch` is the one the host ran,
that rows keep their turn id across turns, and that a cancel reaches the host and comes back with
the host's own after-state.

It costs a Node download, an `npm ci` of the packaged lock and a few model turns. It runs only
when its command line names `--live-paseo-host`; see `paseo_live_host.py` for the world and its
rules.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from agents_remember.cli.paseo_bridge import bridge_call
from agents_remember.cli.paseo_explainer_host import PaseoExplainerHost
from paseo_live_host import (
    ACTOR_MODEL,
    ACTOR_PROVIDER,
    LiveWorld,
    LiveWorldError,
    open_world,
    register_seat,
    require_live_opt_in,
    start_world,
    stop_world,
    stub_calls,
    stub_server,
    turn_end_rows,
    wait_for,
    world_environment,
)

pytestmark = [pytest.mark.integration]

_TURN_SECONDS = 300
# The plugin sends a seat whose turn ended silently a message after this wait.
_SILENT_END_WAIT_SECONDS = 60
_LONG_TURN_SECONDS = 150
_LONG_TURN = f"Use the Bash tool to run `sleep {_LONG_TURN_SECONDS}`, then reply with the single word: slept."


@pytest.fixture(scope="module")
def world(request: pytest.FixtureRequest, module_tmp_path) -> Iterator[LiveWorld]:
    require_live_opt_in(request.config)
    live = open_world(module_tmp_path / "world")
    try:
        start_world(live)
        yield live
    finally:
        stop_world(live)


@pytest.fixture
def host(world: LiveWorld) -> Iterator[LiveWorld]:
    with world_environment(world):
        yield world


def _create_seat(
    world: LiveWorld,
    prompt: str,
    *,
    role: str | None = None,
    parent: str | None = None,
    tools: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """A plain seat on the world's host; returns its id and its first message's id."""
    agent_id = str(uuid.uuid4())
    key = f"l69-live:{agent_id}"
    if role is not None:
        register_seat(world, agent_id, role)
    config = world.config()
    opened = bridge_call(config, "workspace-open", {"cwd": str(world.project)})
    payload: dict[str, Any] = {
        "agentId": agent_id,
        "idempotencyKey": key,
        "workspaceId": opened["workspace"]["id"],
        "provider": ACTOR_PROVIDER,
        "model": ACTOR_MODEL,
        "title": f"L69 live {role or 'seat'}",
        "labels": {"l69-live": role or "seat"},
        "modeId": "bypassPermissions",
        "prompt": prompt,
    }
    if parent is not None:
        payload["parentAgentId"] = parent
    if tools is not None:
        payload["mcpServers"] = {"agents-remember-task": tools}
    reply = bridge_call(config, "agent-create", payload, timeout_seconds=180)
    assert reply["existing"] is False and reply["agent"]["id"] == agent_id
    return agent_id, f"{key}:first-message"


def _wait_turn(world: LiveWorld, agent_id: str, message_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + _TURN_SECONDS
    turn: str | None = None
    while True:
        payload: dict[str, Any] = {"agentId": agent_id, "messageId": message_id, "waitMs": 20000}
        if turn is not None:
            payload["turnId"] = turn
        wait = bridge_call(world.config(), "agent-wait", payload, timeout_seconds=60)["wait"]
        if wait["state"] != "running":
            return wait
        turn = wait.get("turnId") or turn
        if time.monotonic() > deadline:
            raise LiveWorldError(f"the turn of {agent_id} ran past {_TURN_SECONDS} s")


def _wait_running(world: LiveWorld, agent_id: str, message_id: str) -> str | None:
    payload = {"agentId": agent_id, "messageId": message_id, "waitMs": 2000}
    wait = bridge_call(world.config(), "agent-wait", payload, timeout_seconds=60)["wait"]
    assert wait["state"] == "running", wait
    return wait.get("turnId")


def _timeline_items(world: LiveWorld, agent_id: str) -> list[dict[str, Any]]:
    """A seat's timeline items, as the host's own CLI reads them."""
    result = world.cli().call("logs", agent_id, "--json")
    if result.returncode != 0:
        raise LiveWorldError(f"paseo logs {agent_id} failed: {result.stderr}")
    # `paseo logs --json` answers {"agentId": <id>, "items": [<timeline item>, ...]}.
    answer = json.loads(result.stdout)
    assert answer["agentId"] == agent_id, answer
    return [item for item in answer["items"] if isinstance(item, dict)]


def _user_messages(world: LiveWorld, agent_id: str) -> list[str]:
    items = _timeline_items(world, agent_id)
    return [str(item.get("text", "")) for item in items if item.get("type") == "user_message"]


def _row(rows: list[dict[str, Any]], kind: str, reason: str) -> bool:
    return any(row.get("kind") == kind and row.get("reason") == reason for row in rows)


def test_a_hand_off_turn_is_read_through_refetch_and_a_later_turn_keeps_its_own_rows(host):
    parent, first = _create_seat(host, "Reply with the single word: ready.", role="manager")
    assert _wait_turn(host, parent, first)["state"] == "ended"
    child, child_first = _create_seat(
        host,
        "Call the role_message tool of the agents-remember-task server exactly once, with the "
        f"text 'L69 live hand-off' and agent_id '{parent}'. After it answers, reply with the "
        "single word: done.",
        role="worker",
        parent=parent,
        tools=stub_server(host, parent),
    )
    ended = _wait_turn(host, child, child_first)
    assert ended["state"] == "ended" and ended["outcome"] == "finished", ended
    assert [call["text"] for call in stub_calls(host)] == ["L69 live hand-off"]
    # The plugin read the ended turn from the host and found the hand-off in it.
    wait_for(
        lambda: turn_end_rows(host, child),
        lambda rows: _row(rows, "left-alone", "hand-off"),
        60,
        "the hand-off row of the child's first turn",
    )
    # A second turn with no hand-off: the first turn's hand-off must not answer for it.
    message = f"l69-live:{child}:second"
    sent = bridge_call(
        host.config(),
        "agent-send",
        {"agentId": child, "messageId": message, "text": "Reply with the single word: again."},
    )
    assert sent["delivery"]["delivered"] is True
    assert _wait_turn(host, child, message)["outcome"] == "finished"
    rows = wait_for(
        lambda: turn_end_rows(host, child),
        lambda rows: _row(rows, "seat-message", "no hand-off"),
        _SILENT_END_WAIT_SECONDS + 60,
        "the silent-end message for the child's second turn",
    )
    assert [row["reason"] for row in rows if row["kind"] == "left-alone"] == ["hand-off"]
    assert len(stub_calls(host)) == 1
    # A completed hand-off owes the parent no turn-ended line, and the second turn is a first
    # silent end, which goes back to the seat; so no line about the child reaches the parent.
    told = [text for text in _user_messages(host, parent) if f"worker {child}" in text]
    assert told == []


def test_a_cancel_stops_the_exact_running_request_and_returns_the_host_after_state(host):
    seat, first = _create_seat(host, _LONG_TURN)
    _wait_running(host, seat, first)
    # Cancel once the turn has reached its tool call, so a running step is what stops.
    wait_for(
        lambda: _timeline_items(host, seat),
        lambda items: any(item.get("type") == "tool_call" for item in items),
        120,
        "the long turn's tool call",
    )
    tool_seen = time.monotonic()
    config = host.config()
    before = bridge_call(config, "agent-get", {"agentId": seat})["agent"]
    answer = PaseoExplainerHost(config).cancel(seat, request_id="l69-live-cancel")
    assert (answer["agentId"], answer["requestId"]) == (seat, "l69-live-cancel")
    assert answer["requestUncertain"] is False
    assert answer["agent"]["id"] == seat and answer["agent"]["archivedAt"] is None
    stopped = wait_for(
        lambda: bridge_call(config, "agent-state", {"agentId": seat})["agent"],
        lambda state: state["turnActive"] is False,
        60,
        "the cancelled seat's turn to stop",
    )
    assert stopped["archivedAt"] is None
    # The turn's tool runs `sleep 150`; a turn that is idle this early was stopped by the cancel,
    # not ended by its own reply. The bridge's `outcome` word is derived from whether the agent
    # left text afterwards, which a cancelled Claude turn sometimes does, so it is no evidence.
    assert time.monotonic() - tool_seen < _LONG_TURN_SECONDS - 30
    after = bridge_call(config, "agent-get", {"agentId": seat})["agent"]
    kept = ("id", "provider", "model", "thinkingOptionId", "title", "labels", "workspaceId", "cwd")
    assert {key: after[key] for key in kept} == {key: before[key] for key in kept}
    assert after["archivedAt"] is None


def test_a_cancel_of_a_seat_the_host_does_not_have_is_request_uncertain(host):
    missing = str(uuid.uuid4())
    answer = PaseoExplainerHost(host.config()).cancel(missing, request_id="l69-live-missing")
    assert answer == {
        "status": "cancelled",
        "agentId": missing,
        "requestId": "l69-live-missing",
        "turnStopped": False,
        "requestUncertain": True,
    }
