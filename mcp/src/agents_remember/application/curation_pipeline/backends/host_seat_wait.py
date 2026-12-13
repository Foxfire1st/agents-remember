"""Wait on one seat's answer under a deadline, always through the host's own turn read.

Every turn is followed with :meth:`HostPort.read_turn`, including the first: the seat is created
idle and its first prompt travels in :meth:`HostPort.send_message`, so no turn's text ever comes
through the host's status read, whose final text is truncated. The bridge call itself waits, so
each read asks for a bounded slice clamped to the time left; a turn that is still running hands
back its own turn id, and the next slice follows that id. There is no sleep between reads: the
host call is the wait, and a second loop on top of it would only multiply bridge calls.

A permission prompt is checked before anything else in every answer, so a seat that asks for
permission is never waited on. A turn the host cannot follow (not found, archived, unreachable,
unreadable, or ended without text) fails the wait at once instead of consuming the deadline, and
a truncated turn text is an explicit failure rather than a quietly shortened answer.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import (
    AgentReading,
    MessageDelivery,
    MessageSend,
    TurnQuery,
    TurnRead,
)

#: One read's slice, well inside the limit every bridge call has to end within.
WAIT_SLICE_SECONDS = 40


class SeatReader(Protocol):
    """The host reads a seat wait needs; a bound ``HostPort`` satisfies it as it is."""

    def read_seat(self, config: McpRuntimeConfig, agent_id: str) -> AgentReading: ...

    def read_turn(self, config: McpRuntimeConfig, query: TurnQuery) -> TurnRead: ...


@dataclass(frozen=True, slots=True)
class SeatObservation:
    """One wait's bounded answer: the reply text, the failure, or the permission refusal."""

    text: str | None = None
    error: str | None = None
    permission_refused: bool = False


@dataclass(frozen=True, slots=True)
class SeatWatch:
    """The bounds of one seat wait: its deadline and the two clocks a test can replace."""

    deadline_seconds: float
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    poll_seconds: float = 0.0


@dataclass(frozen=True, slots=True)
class SentTurn:
    """One message a send delivered: the query ``read_turn`` needs to follow its own turn."""

    agent_id: str
    send: MessageSend
    delivery: MessageDelivery


def await_turn(
    host: SeatReader,
    config: McpRuntimeConfig,
    turn: SentTurn,
    watch: SeatWatch,
) -> SeatObservation:
    """Follow the turn one delivered message opened, in bounded slices, until it settles.

    A message the host reports as ``steered`` was handed to a turn that was already running;
    the bridge follows it from that turn to the next one, so the query keeps ``steered``.
    """
    deadline = watch.clock() + watch.deadline_seconds
    turn_id = turn.delivery.turn_id
    steered = turn.delivery.taken == "steered"
    while True:
        remaining = deadline - watch.clock()
        if remaining <= 0:
            return SeatObservation(error="timeout")
        query = TurnQuery(
            agent_id=turn.agent_id,
            message_id=turn.send.message_id,
            turn_id=turn_id,
            steered=steered,
            wait_ms=max(1, int(min(remaining, WAIT_SLICE_SECONDS) * 1000)),
        )
        read = host.read_turn(config, query)
        observation = _turn_observation(host, config, turn.agent_id, read)
        if observation is not None:
            return observation
        if read.state != "running":
            return SeatObservation(error=f"turn_{read.state}:{read.reason or 'unavailable'}")
        if read.turn_id:
            turn_id = read.turn_id
        if watch.poll_seconds > 0:
            watch.sleep(watch.poll_seconds)


def _turn_observation(
    host: SeatReader, config: McpRuntimeConfig, agent_id: str, read: TurnRead
) -> SeatObservation | None:
    """One ``read_turn`` answer, or ``None`` while the turn is still running."""
    if read.state == "running":
        return None
    if read.state == "permission":
        return SeatObservation(permission_refused=True, error="permission_refused")
    if read.state == "ended":
        return _ended(read)
    if read.state == "unavailable":
        return _unavailable(host, config, agent_id, read)
    return SeatObservation(error=f"turn_{read.state}:{read.reason or 'unreadable'}")


def _ended(read: TurnRead) -> SeatObservation:
    """A finished turn's answer, or the reason it holds none."""
    if read.later_turn:
        return SeatObservation(error=f"turn_later_turn:{read.reason or 'superseded'}")
    if read.error is not None:
        return SeatObservation(error=f"seat_turn_failed: {read.error}")
    if read.outcome in ("failed", "cancelled"):
        return SeatObservation(error=f"seat_turn_failed: {read.outcome}")
    if read.text_truncated:
        return SeatObservation(error="seat_turn_text_truncated")
    if read.text is None:
        return SeatObservation(error="seat_turn_ended_without_reply")
    return SeatObservation(text=read.text)


def _unavailable(
    host: SeatReader, config: McpRuntimeConfig, agent_id: str, read: TurnRead
) -> SeatObservation:
    """Name why the turn cannot be followed, from the seat's own state when it can be read."""
    reason = read.reason or "no reason"
    try:
        reading = host.read_seat(config, agent_id)
    except Exception:  # the turn read already failed; the seat read must not add a failure
        return SeatObservation(error=f"turn_unavailable:{reason}")
    return _reading_failure(reading) or SeatObservation(error=f"turn_unavailable:{reason}")


def _reading_failure(reading: AgentReading) -> SeatObservation | None:
    """A seat that cannot answer, as the refusal its own state names."""
    if reading.pending_permission is not None or reading.attention == "permission":
        return SeatObservation(permission_refused=True, error="permission_refused")
    code = _failure_code(reading)
    return None if code is None else SeatObservation(error=code)


def _failure_code(reading: AgentReading) -> str | None:
    """The seat's own failure, or ``None`` when its state names none."""
    checks = (
        (not reading.reachable, f"seat_unreachable:{reading.unreachable_reason or 'no reason'}"),
        (not reading.found, "seat_not_found"),
        (reading.archived, "seat_archived"),
        (reading.lifecycle == "error", f"seat_error:{reading.error or 'error'}"),
        (reading.session_closed, "seat_session_closed"),
        (reading.error is not None, f"seat_turn_failed: {reading.error}"),
    )
    for applies, code in checks:
        if applies:
            return code
    return None
