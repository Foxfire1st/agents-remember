"""The Paseo adapter answers every agent-host operation through the existing native bindings."""

from __future__ import annotations

import inspect
from typing import Any

import pytest
from agents_remember.cli import paseo_bridge, paseo_status
from agents_remember.cli.paseo_host import PaseoHost
from agents_remember.errors import HostPortUnbound
from agents_remember.models.host import port
from agents_remember.models.host.port import AgentReading, HostPort


def _config() -> Any:
    return object()


def test_the_adapter_offers_every_operation_of_the_port() -> None:
    adapter: HostPort = PaseoHost()
    declared = {
        name
        for name, member in inspect.getmembers(HostPort, inspect.isfunction)
        if not name.startswith("_")
    }

    assert declared
    assert {name for name in declared if not callable(getattr(adapter, name, None))} == set()


def test_an_archive_answer_keeps_each_fact_the_host_stated(monkeypatch) -> None:
    asked: list[tuple[str, dict[str, Any], float | None]] = []

    def bridge(config, command, payload, *, timeout_seconds=None):
        asked.append((command, payload, timeout_seconds))
        return {"agentId": "a1", "found": True, "archived": False, "alreadyArchived": None}

    monkeypatch.setattr(paseo_bridge, "bridge_call", bridge)

    # load-independent: the budget is only handed to a recording stand-in; nothing waits.
    reply = PaseoHost().archive_seat(_config(), "a1", timeout_seconds=2.0)

    assert asked == [("agent-archive", {"agentId": "a1"}, 2.0)]
    assert (reply.agent_id, reply.found, reply.archived, reply.already_archived) == (
        "a1",
        True,
        False,
        None,
    )
    assert reply.reason is None
    assert reply.text == repr(
        {"agentId": "a1", "found": True, "archived": False, "alreadyArchived": None}
    )


def test_an_archive_refusal_carries_the_hosts_own_reason(monkeypatch) -> None:
    monkeypatch.setattr(
        paseo_bridge,
        "bridge_call",
        lambda *args, **kwargs: {"found": True, "archived": False, "reason": "busy"},
    )

    reply = PaseoHost().archive_seat(_config(), "a1")

    assert (reply.reason, reply.text) == ("busy", "busy")


@pytest.mark.parametrize(("named", "expected"), [("srv", "srv"), ("", None), (7, None)])
def test_only_a_named_server_id_counts(monkeypatch, named: object, expected: str | None) -> None:
    monkeypatch.setattr(paseo_bridge, "bridge_call", lambda *args, **kwargs: {"serverId": named})

    assert PaseoHost().runtime_server_id(_config()) == expected


def test_a_seat_read_goes_through_the_native_binding_current_at_call_time(monkeypatch) -> None:
    reading = AgentReading(found=False)
    monkeypatch.setattr(paseo_status, "read_agent", lambda config, agent_id: reading)

    assert PaseoHost().read_seat(_config(), "a1") is reading


def test_an_unbound_process_is_refused_by_name_and_a_binding_resolves_once(monkeypatch) -> None:
    monkeypatch.setattr(port, "_SUPPLIER", [])
    monkeypatch.setattr(port, "_BOUND", [])
    with pytest.raises(HostPortUnbound, match="no agent host is bound"):
        port.host_port()

    made: list[PaseoHost] = []

    def supplier() -> PaseoHost:
        made.append(PaseoHost())
        return made[-1]

    port.bind_host_port(supplier)
    assert made == []
    first = port.host_port()
    assert port.host_port() is first
    assert made == [first]
