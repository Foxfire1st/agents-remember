"""The answer's dashboardAddress is answered only when something serves it (L188-B24, 7c1153ee).

MIK-R196 rule 1 has the one call return the address at which the user continues setup. On the cold
install the host stage started the daemon on the block's ``listen`` (8766) and nothing on the embed
``dashboardOrigin`` (8765), so the answer published a URL that answered nothing. These tests pin the
two halves of the repair: the address is answered after the product's own dashboard owner has been
asked and the origin answers, and when it does not answer the answer carries the reason instead.
"""

from __future__ import annotations

import types
from typing import Any

import pytest
from agents_remember.cli import dashboard_address as owner
from agents_remember.cli import paseo_bridge, paseo_host
from agents_remember.models.host import port as port_module

PORT = 8765


def _config() -> Any:
    return types.SimpleNamespace(dashboard=types.SimpleNamespace(port=PORT))


def test_an_address_is_answered_only_after_the_origin_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []
    outcome = types.SimpleNamespace(action="started", detail="a dashboard was started")
    monkeypatch.setattr(
        "agents_remember.serving.daemon.ensure", lambda *a, **k: asked.append(a) or outcome
    )
    monkeypatch.setattr(owner, "_origin_answer", lambda host, port: (True, "HTTP 200"))

    answer = owner.dashboard_address_for(_config())

    assert asked, "the dashboard owner is asked before the address is answered"
    assert answer == {"dashboardAddress": f"http://127.0.0.1:{PORT}/"}


def test_a_dashboard_that_does_not_answer_is_reported_not_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outcome = types.SimpleNamespace(action="failed", detail="nothing came up")
    monkeypatch.setattr("agents_remember.serving.daemon.ensure", lambda *a, **k: outcome)
    monkeypatch.setattr(
        owner, "_origin_answer", lambda host, port: (False, "ConnectionRefusedError")
    )

    answer = owner.dashboard_address_for(_config())

    assert answer["dashboardAddress"] is None, "a dead pointer is never published as the address"
    detail = answer["dashboardAddressDetail"]
    assert f"http://127.0.0.1:{PORT}/" in detail and "failed" in detail
    assert "no dashboard answers" in detail


def test_a_dashboard_owner_that_raises_is_reported_the_same_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("the dashboard owner is unavailable")

    monkeypatch.setattr("agents_remember.serving.daemon.ensure", broken)
    monkeypatch.setattr(
        owner, "_origin_answer", lambda host, port: (False, "ConnectionRefusedError")
    )

    answer = owner.dashboard_address_for(_config())

    assert answer["dashboardAddress"] is None
    assert "OSError" in answer["dashboardAddressDetail"]


def test_a_page_that_is_not_served_is_not_a_continuation(monkeypatch: pytest.MonkeyPatch) -> None:
    """The review of 221: a 503 "no cockpit bundle" page is the origin speaking, not serving."""

    outcome = types.SimpleNamespace(action="adopted", detail="this world's dashboard")
    monkeypatch.setattr("agents_remember.serving.daemon.ensure", lambda *a, **k: outcome)
    monkeypatch.setattr(owner, "_origin_answer", lambda host, port: (False, "HTTP 503"))

    answer = owner.dashboard_address_for(_config())

    assert answer["dashboardAddress"] is None
    assert "HTTP 503" in answer["dashboardAddressDetail"]


def test_an_owner_that_failed_is_not_published_over_a_listening_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The review of 221: a TCP accept must not carry an ensure failure through as an address."""

    outcome = types.SimpleNamespace(action="failed", detail="the dashboard never came up")
    monkeypatch.setattr("agents_remember.serving.daemon.ensure", lambda *a, **k: outcome)
    monkeypatch.setattr(owner, "_origin_answer", lambda host, port: (True, "HTTP 200"))

    answer = owner.dashboard_address_for(_config())

    assert answer["dashboardAddress"] is None
    assert "'failed'" in answer["dashboardAddressDetail"]
    assert "HTTP 200" in answer["dashboardAddressDetail"]


def _paseo_config(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A configuration whose host runtime embeds nothing, as the host reads it by name."""

    runtime = types.SimpleNamespace(embed=[])
    monkeypatch.setattr(paseo_host, "configured_paseo_runtime", lambda _config: runtime)
    return types.SimpleNamespace()


def test_chat_address_for_surfaces_host_adapter_import_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host adapter whose bridge cannot be imported raises its real ImportError, not another."""

    def failing_adapter() -> Any:
        raise ModuleNotFoundError(
            "simulated missing paseo_bridge", name="agents_remember.cli.paseo_bridge"
        )

    monkeypatch.setattr(port_module, "_SUPPLIER", [failing_adapter])
    monkeypatch.setattr(port_module, "_BOUND", [])

    with pytest.raises(ModuleNotFoundError, match="simulated missing paseo_bridge"):
        owner.chat_address_for(_paseo_config(monkeypatch), "agent-1")


def test_chat_address_for_reports_bridge_failure_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A PaseoBridgeFailure from bridge_call is still caught and reported as chatAddressDetail."""

    def failing_call(*_args: Any, **_kwargs: Any) -> Any:
        raise paseo_bridge.PaseoBridgeFailure("paseo_daemon_unreachable", "daemon offline")

    monkeypatch.setattr(paseo_bridge, "bridge_call", failing_call)

    answer = owner.chat_address_for(_paseo_config(monkeypatch), "agent-1")

    assert answer == {"chatAddress": None, "chatAddressDetail": "daemon offline"}
