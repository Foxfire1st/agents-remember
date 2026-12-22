"""Outer foreground observer debt preview and exact-ID fail-closed archive settlement.

Archives outer ``ar-curator-observer`` Paseo seats separately from inner Cloud seats,
keeping ``create_uncertain`` debt owed unless Paseo confirms archival of the exact minted
``agentId``. All receipt transitions route exclusively through ``PipelineSeatStore``.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.cli.pipeline.observer_journal import (
    mark_observer_binding_closed,
    remove_refused_observer_artifacts,
)
from agents_remember.cli.pipeline.seat_store import (
    ObserverState,
    ObserverStatus,
    PipelineSeatStore,
    SeatIdentityGuard,
    now_iso,
)
from agents_remember.errors import HostCallFailure
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import AgentReading, HostPort, SeatArchiveReply, host_port

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OuterObserverSettleResult:
    """Structured result of settling outer observer debt on Paseo."""

    settled: bool
    uncertain: bool = False
    reason: str | None = None
    status: ObserverStatus = "unattached"


def _preview_reading_debt(state: ObserverState, agent_id: str, reading: AgentReading) -> str | None:
    if not reading.reachable:
        return reading.unreachable_reason or f"Observer {agent_id} could not be reached on Paseo."
    if state.status == "create_uncertain":
        if reading.found and reading.archived:
            return None
        return (
            f"Foreground Curator observer {agent_id} creation was unresolved; "
            "host absence or active state keeps archival debt owed until confirmed archived."
        )
    if reading.found and not reading.archived:
        return f"Foreground Curator observer seat {agent_id} is still live on Paseo."
    return None


def preview_outer_observer_debt(
    config: McpRuntimeConfig, receipt: Mapping[str, Any], *, timeout_seconds: float = 10.0
) -> str | None:
    """Read-only check for an unarchived or create-uncertain outer observer seat on Paseo."""
    try:
        state = ObserverState.from_receipt(receipt)
    except ValueError as error:
        return str(error)
    agent_id = str(receipt.get("agentId") or "")
    if state.status in {"unattached", "archived"} or not agent_id:
        return None
    try:
        reading = host_port().probe_seat(config, agent_id, timeout_seconds)
    except HostCallFailure as error:
        return f"Foreground Curator observer {agent_id} could not be probed on Paseo: {error}"
    return _preview_reading_debt(state, agent_id, reading)


def _observer_receipt_guard(
    receipt: Mapping[str, Any], *, allow_closing: bool = False
) -> SeatIdentityGuard:
    return SeatIdentityGuard.from_receipt(
        receipt,
        allow_closing=allow_closing,
        allow_retired=False,
        allow_retire_intent=True,
        check_repair_round=True,
        require_guided_pipeline=False,
    )


def _effective_receipt_for_settle(
    receipt_path: Path, receipt: Mapping[str, Any]
) -> Mapping[str, Any]:
    with contextlib.suppress(Exception):
        latest = PipelineSeatStore.read_matching(
            receipt_path, _observer_receipt_guard(receipt, allow_closing=True)
        )
        if latest is not None:
            return latest
    return receipt


def _evaluate_archive_reply(
    state: ObserverState, agent_id: str, reply: SeatArchiveReply
) -> OuterObserverSettleResult | None:
    if state.status == "create_uncertain":
        # Host absence (found=False) must NOT clear unresolved creation debt; require exact-ID archive.
        if reply.agent_id == agent_id and reply.archived is True:
            return None
        if reply.found is False:
            reason = (
                f"Foreground Curator observer {agent_id} creation was unresolved; "
                "host absence does not clear owed archival debt until confirmed archived."
            )
        elif reply.agent_id != agent_id:
            reason = f"Observer archive reply agentId {reply.agent_id!r} != {agent_id!r}; keeping debt owed."
        else:
            reason = f"Observer {agent_id} could not be confirmed archived ({reply.reason or reply.text})."
        return OuterObserverSettleResult(False, True, reason, "create_uncertain")
    if (reply.archived is True and reply.agent_id in {None, agent_id}) or reply.found is False:
        return None
    return OuterObserverSettleResult(
        False,
        False,
        f"Observer {agent_id} could not be confirmed archived ({reply.reason or reply.text}).",
        "attached",
    )


def persist_observer_create_uncertain(
    receipt_path: Path,
    receipt: Mapping[str, Any],
    state: ObserverState,
    *,
    allow_closing: bool = False,
) -> bool:
    """Persist ``create_uncertain`` observer debt via ``PipelineSeatStore``."""
    try:
        tx = PipelineSeatStore.transition(
            receipt_path,
            _observer_receipt_guard(receipt, allow_closing=allow_closing),
            lambda cur: (state.apply_to_receipt(cur), cur)[1],
            archive_update=False,
        )
    except (OSError, ValueError):
        return False
    return tx.committed


@dataclass(frozen=True, slots=True)
class ObserverRollbackRequest:
    """Target receipt and uncertain observer state for failed-attach rollback."""

    receipt_path: Path
    receipt: Mapping[str, Any]
    state: ObserverState
    allow_closing: bool = False


def rollback_or_mark_uncertain(
    config: McpRuntimeConfig,
    request: ObserverRollbackRequest,
    *,
    host: HostPort | None = None,
) -> bool:
    """Try exact-ID archive on rollback; persist ``create_uncertain`` if unconfirmed.

    Returns ``True`` when archival was confirmed (artifacts cleaned up), ``False`` when
    ``create_uncertain`` debt remains owed on the receipt.
    """
    agent_id = str(request.receipt.get("agentId") or "")
    bound = host if host is not None else host_port()
    confirmed = not agent_id
    if not confirmed:
        with contextlib.suppress(Exception):
            reply = bound.archive_seat(config, agent_id)
            confirmed = reply.agent_id == agent_id and reply.archived is True
    if confirmed:
        jpath = Path(request.state.journal_path) if request.state.journal_path else None
        bpath = Path(request.state.binding_path) if request.state.binding_path else None
        remove_refused_observer_artifacts(jpath, bpath)
        return True
    persisted = persist_observer_create_uncertain(
        request.receipt_path, request.receipt, request.state, allow_closing=request.allow_closing
    )
    if not persisted:
        logger.warning(
            "Could not persist create_uncertain observer debt on %s for agent %s.",
            request.receipt_path,
            agent_id,
        )
    return False


def _commit_observer_archived(receipt_path: Path, effective: Mapping[str, Any]) -> None:
    archived_at = now_iso()

    def _mark_archived(current: dict[str, Any]) -> dict[str, Any]:
        cur = ObserverState.from_receipt(current)
        ObserverState(
            "archived", cur.attempt_id, cur.journal_path, cur.binding_path, archived_at
        ).apply_to_receipt(current)
        return current

    with contextlib.suppress(OSError, ValueError):
        PipelineSeatStore.transition(
            receipt_path,
            _observer_receipt_guard(effective, allow_closing=True),
            _mark_archived,
            archive_update=False,
        )


def settle_outer_observer_seat(
    config: McpRuntimeConfig,
    receipt_path: Path,
    receipt: Mapping[str, Any],
    *,
    close_binding: bool = True,
) -> OuterObserverSettleResult:
    """Archive outer foreground observer debt with exact-ID fail-closed ``create_uncertain`` rules."""
    effective = _effective_receipt_for_settle(receipt_path, receipt)
    try:
        state = ObserverState.from_receipt(effective)
    except ValueError as error:
        return OuterObserverSettleResult(False, True, str(error), "create_uncertain")
    if state.status in {"unattached", "archived"}:
        if close_binding:
            mark_observer_binding_closed(effective)
        return OuterObserverSettleResult(True, False, status=state.status)
    agent_id = str(effective.get("agentId") or "")
    if not agent_id:
        return OuterObserverSettleResult(True, False, status="unattached")
    try:
        reply = host_port().archive_seat(config, agent_id)
    except HostCallFailure as error:
        return OuterObserverSettleResult(
            False,
            state.status == "create_uncertain",
            f"Could not archive foreground Curator observer {agent_id}: {error}",
            state.status,
        )
    owed = _evaluate_archive_reply(state, agent_id, reply)
    if owed is not None:
        return owed
    if close_binding:
        mark_observer_binding_closed(effective)
    _commit_observer_archived(receipt_path, effective)
    return OuterObserverSettleResult(True, False, status="archived")
