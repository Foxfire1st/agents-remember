"""Refresh a saved execution from its agent's state, and reconcile a new request with it.

Every refresh reads the agent once and applies the first matching row of the status table
(``paseo_status``, PNT-R07). The read changes nothing in the runtime; the receipt is rewritten
only when the row changes what it holds, and never when the host cannot be reached.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from agents_remember.application.seat_retirement_scope import retirement_scope_refusal
from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.pipeline.seat_store import is_guided_pipeline_receipt
from agents_remember.cli.role_activity import resume_role_agent
from agents_remember.cli.role_held_store import (
    HostClosure,
    begin_held_generation,
    held_seat_ref,
    receipt_is_closed,
    receipt_is_explicitly_retired,
)
from agents_remember.cli.role_launch_receipts import (
    _archive_receipt,
    _execute_prepared_launch,
    _leaf_is_closing,
    _now_iso,
    _public_execution,
    _read_receipt,
    _request_digest,
    _same_request_receipt,
    _write_receipt,
    is_deferred_held_receipt,
)
from agents_remember.cli.role_retirement_receipt import (
    Retirement,
    RetirementUpdate,
    hold_retirement,
    replacement_request_of,
    settle_retirement,
)
from agents_remember.cli.role_step_up_decisions import record_step_up
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import AgentReading, host_port
from agents_remember.models.role_identity import LEAF_ROLES
from agents_remember.models.role_launcher import RoleDispatchRequest, RoleSelection

_CLOSED_STATUSES = frozenset({"completed", "failed", "stopped"})


def execution_is_closed(status: object) -> bool:
    """Whether the existing execution state permits a replacement start."""
    return status in _CLOSED_STATUSES or status == "rejected"


class HostUnreachableRefusal(HTTPException):
    """A request refused because the runtime gave no usable answer for it.

    The dispatch route answers it with ``hostUnreachable: true`` beside the detail.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(status_code=409, detail=detail)


# The receipt fields a row may change; a refresh that changes none of them writes nothing.
_ROW_FIELDS = ("status", "detail", "canRevive", "result", "resumeRefused")


@dataclass(frozen=True, slots=True)
class _Replacement:
    """The replacement a start asks for: who asks, and which holder goes first."""

    started_by: StartingAgent | None = None
    replaces_agent_id: str | None = None
    interrupt_turn: bool = False
    request_id: str | None = None
    step_up: bool = False


def _reconcile_prior_execution(
    config: McpRuntimeConfig,
    path: Path,
    request: RoleDispatchRequest,
    request_digest: str,
    replacement: _Replacement | None = None,
) -> JSONResponse | None:
    current = _read_receipt(path)
    if current is None:
        return None
    if current.get("requestId") == str(request.request_id):
        legacy_digest = (
            _request_digest(request, request, role_name="system-specialist")
            if current.get("role") == "system-specialist" and request.role == "investigator"
            else request_digest
        )
        if current.get("requestDigest") not in {request_digest, legacy_digest}:
            raise HTTPException(
                status_code=409,
                detail="This request id is already bound to different AR task or agent-selection content.",
            )
        record_step_up(config, current)
        status = current.get("status")
        if status in {"starting", "unknown"} and not is_guided_pipeline_receipt(current):
            return _execute_prepared_launch(config, path, current)
        if (
            (status == "stopped" or (status == "rejected" and current.get("stepUp")))
            and isinstance(current.get("replayRequest"), dict)
            and not receipt_is_explicitly_retired(current)
            and not _leaf_is_closing(current)
        ):
            return _restart_closed_execution(config, path, current)
        return JSONResponse(_refresh_execution(config, path, current))
    replacement = replacement or _Replacement(request_id=str(request.request_id))
    if str(current.get("role")) in LEAF_ROLES or str(request.role) in LEAF_ROLES:
        return _reconcile_leaf_occupancy(
            config,
            path,
            current,
            replacement,
        )
    return _reconcile_non_leaf(config, path, current, replacement)


def _reconcile_non_leaf(
    config: McpRuntimeConfig, path: Path, current: dict[str, Any], replacement: _Replacement
) -> None:
    # A new start owns the closed predecessor's settlement. Its host read classifies
    # closure without stamping a host archive ahead of that replacement.
    reading = read_execution_agent(config, current)
    status = (
        {"status": "stopped"}
        if reading is not None and _archived_or_gone(reading)
        else apply_execution_reading(path, current, reading)
    )
    if status.get("hostUnreachable") is True:
        # The agent could not be read, so nobody knows whether the execution is open: its saved
        # status may be stale, and a new launch would archive an agent that is at work.
        raise HostUnreachableRefusal(
            "The Paseo runtime cannot be reached, so the open-execution rule cannot be applied "
            f"to this AR role selection (request {current.get('requestId')}, last known status "
            f"{status['status']}); nothing was started or archived. "
            f"{status['hostUnreachableReason']}"
        )
    if not execution_is_closed(status["status"]):
        raise HTTPException(
            status_code=409,
            detail=(
                "This AR role selection already has an open execution (request "
                f"{current.get('requestId')}, status {status['status']}). Refresh, retry or "
                "revive it before starting another."
            ),
        )
    with exclusive_file_lock(path, "role execution receipt"):
        current = _same_request_receipt(path, current)
        if current.get("status") != "rejected" and not isinstance(current.get("retiredBy"), dict):
            holder = str(current["agentId"])
            caller = _replacement_caller(config, current, holder, replacement)
            update = hold_retirement(path, current, _replacement_intent(caller, replacement))
            current = _replacement_receipt(update)
        _archive_receipt(path, current)


def _restart_closed_execution(
    config: McpRuntimeConfig, path: Path, receipt: dict[str, Any]
) -> JSONResponse:
    ref = held_seat_ref(path, receipt)
    host_state = None
    if not receipt_is_closed(receipt):
        reading = host_port().read_seat(config, ref.agent_id)
        host_state = _host_closure(reading)
        if host_state is None:
            return JSONResponse(_apply_reading(path, receipt, reading))
    begin_held_generation(
        ref, receipt_updates={"status": "starting", "updatedAt": _now_iso()}, host_state=host_state
    )
    restarted = _read_receipt(path)
    assert restarted is not None, "the restarted launch receipt was written"
    return _execute_prepared_launch(config, path, restarted)


def _reconcile_leaf_occupancy(
    config: McpRuntimeConfig,
    path: Path,
    current: dict[str, Any],
    replacement: _Replacement,
) -> JSONResponse | None:
    """One seat holds one agent (MIK-R100 rule 9): the occupied-seat contract."""

    from agents_remember.cli.pipeline.seat_store import (  # noqa: PLC0415
        is_guided_pipeline_receipt,
    )
    from agents_remember.cli.pipeline.worker_lifecycle import (  # noqa: PLC0415
        reconcile_pipeline_leaf_occupancy,
    )

    if is_guided_pipeline_receipt(current):
        return reconcile_pipeline_leaf_occupancy(config, path, current, replacement)
    if is_deferred_held_receipt(current):
        return _reconcile_deferred_held_leaf(config, path, current, replacement)
    return _reconcile_host_leaf_occupancy(config, path, current, replacement)


def _reconcile_host_leaf_occupancy(
    config: McpRuntimeConfig,
    path: Path,
    current: dict[str, Any],
    replacement: _Replacement,
) -> JSONResponse | None:
    holder = _recorded_agent_id(current)
    if holder is None:
        if str(current.get("status")) in {"starting", "unknown"}:
            # The seat is held by no agent yet, but a launch of it is still in
            # flight: archiving its receipt would steal the seat mid-launch.
            raise HTTPException(
                status_code=409,
                detail=(
                    "A launch of this leaf seat is still in flight (request "
                    f"{current.get('requestId')}, status {current.get('status')}); "
                    "nothing was started or archived. Start again after that launch settles."
                ),
            )
        _archive_receipt(path, current)
        return None
    reading = host_port().read_seat(config, holder)
    if not reading.reachable:
        raise HostUnreachableRefusal(
            "The Paseo runtime cannot be reached, so the holder of this leaf seat "
            f"(agent {holder}) cannot be read; nothing was started or archived. "
            f"{reading.unreachable_reason}"
        )
    host_state = _host_closure(reading)
    replaces_agent_id = replacement.replaces_agent_id
    if host_state is not None:
        if replaces_agent_id == holder and not replacement.step_up:
            _replacement_caller(config, current, holder, replacement)
        with exclusive_file_lock(path, "role execution receipt"):
            current = _same_request_receipt(path, current)
            reserved = replacement_request_of(current)
            if current.get("retireIntent") is not None and (
                reserved is None or reserved != replacement.request_id
            ):
                raise _pending_retirement(current)
            _observe_host_archive(path, current, reading)
            _archive_receipt(
                path,
                _same_request_receipt(path, current),
                host_state=host_state if holder == current.get("agentId") else None,
            )
        return None
    if replaces_agent_id is not None:
        if replaces_agent_id != holder:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Agent {replaces_agent_id} holds no seat of this leaf selection; "
                    f"its holder is agent {holder}. Nothing was archived. Start again "
                    "with the holder's agent id, or without a replacement."
                ),
            )
        caller = _replacement_caller(config, current, holder, replacement)
        _require_step_up_idle(config, reading, holder, replacement)
        _require_holder_interruptible(config, reading, holder, replacement.interrupt_turn)
        _reserve_leaf_predecessor(path, current, caller, replacement)
        return None
    owner = current.get("parentAgentId")
    started = f"agent {owner}" if isinstance(owner, str) and owner else "the launcher"
    raise HTTPException(
        status_code=409,
        detail=(
            f"This leaf seat is held by agent {holder}, started by {started}. A start with "
            f"the holder's own request id ({current.get('requestId')}) reconciles it; a new "
            "request id is refused while the holder is not archived. To replace the holder, "
            "start again with replacesAgentId naming it; a start by hand from the launcher "
            "follows the same rule and offers the replacing start on this line."
        ),
    )


def _reconcile_deferred_held_leaf(
    config: McpRuntimeConfig,
    path: Path,
    current: dict[str, Any],
    replacement: _Replacement,
) -> None:
    """Apply Rule 9 occupancy to a held leaf seat whose host agent does not yet exist."""
    if isinstance(current.get("retiredBy"), dict) or _leaf_is_closing(current):
        _archive_receipt(path, current)
        return None
    holder = str(current["agentId"])
    replaces_agent_id = replacement.replaces_agent_id
    if replaces_agent_id is not None:
        if replaces_agent_id != holder:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Agent {replaces_agent_id} holds no seat of this leaf selection; "
                    f"its holder is agent {holder}. Nothing was archived. Start again "
                    "with the holder's agent id, or without a replacement."
                ),
            )
        caller = _replacement_caller(config, current, holder, replacement)
        with exclusive_file_lock(path, "role execution receipt"):
            intent = _replacement_intent(caller, replacement)
            update = hold_retirement(path, current, intent)
            current = _replacement_receipt(update)
            if update.state == "held" and "replaceAuthorizedAt" not in current:
                current["replaceAuthorizedBy"] = caller
                current["replaceAuthorizedAt"] = current["retireIntent"]["at"]
                _write_receipt(path, current)
            settled = settle_retirement(path, current, intent)
            if settled.state in {"recorded", "already-retired"}:
                current = settled.receipt
            _archive_receipt(path, current)
        return None
    owner = current.get("parentAgentId")
    started = f"agent {owner}" if isinstance(owner, str) and owner else "the launcher"
    raise HTTPException(
        status_code=409,
        detail=(
            f"This leaf seat is held by agent {holder}, started by {started}. A start with "
            f"the holder's own request id ({current.get('requestId')}) reconciles it; a new "
            "request id is refused while the holder is not archived. To replace the holder, "
            "start again with replacesAgentId naming it; a start by hand from the launcher "
            "follows the same rule and offers the replacing start on this line."
        ),
    )


def _replacement_caller(
    config: McpRuntimeConfig, current: dict[str, Any], holder: str, replacement: _Replacement
) -> str:
    started_by = replacement.started_by
    if started_by is None:
        return "the launcher"
    if replacement.step_up:
        starter = current.get("parentAgentId")
        if started_by.agent_id != starter:
            owner = f"agent {starter}" if starter else "the launcher"
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Agent {started_by.agent_id} did not start the holder (agent {holder}) "
                    f"and cannot replace it; only {owner} can. Nothing was archived."
                ),
            )
    else:
        selection = RoleSelection.model_validate(current["selection"])
        refusal = retirement_scope_refusal(config, started_by, holder, selection)
        if refusal is not None:
            raise HTTPException(status_code=409, detail=refusal)
    return f"agent {started_by.agent_id}"


def _reserve_leaf_predecessor(
    path: Path, current: dict[str, Any], caller: str, replacement: _Replacement
) -> None:
    with exclusive_file_lock(path, "role execution receipt"):
        update = hold_retirement(path, current, _replacement_intent(caller, replacement))
        current = _replacement_receipt(update)
        if update.state == "held" and "replaceAuthorizedAt" not in current:
            current["replaceAuthorizedBy"] = caller
            current["replaceAuthorizedAt"] = current["retireIntent"]["at"]
            _write_receipt(path, current)
        _archive_receipt(path, current)


def _replacement_receipt(update: RetirementUpdate) -> dict[str, Any]:
    if update.state == "pending-conflict":
        raise _pending_retirement(update.receipt)
    if update.state == "receipt-changed":
        raise HTTPException(status_code=409, detail="The predecessor receipt changed. Start again.")
    return update.receipt


def _pending_retirement(receipt: dict[str, Any]) -> HTTPException:
    replacing = replacement_request_of(receipt)
    retry = (
        f"Retry the replacing start with request id {replacing}."
        if replacing is not None
        else "Retry that retire_child call before replacing the seat."
    )
    return HTTPException(
        status_code=409,
        detail=f"Agent {receipt['agentId']} has an unfinished retirement. {retry}",
    )


def _require_holder_interruptible(
    config: McpRuntimeConfig,
    reading: AgentReading,
    holder: str,
    interrupt_turn: bool,
) -> None:
    """Rule 8, and MIK-R190 rule 4: a working holder is replaced only on the word.

    A holder in a turn, and a holder that works only by its own running subagents,
    are both the same case: replacing it archives it, and archiving cancels the
    turn and the subagents.
    """

    if interrupt_turn:
        return
    if reading.turn_active or reading.lifecycle == "running":
        raise HTTPException(
            status_code=409,
            detail=(
                f"Agent {holder} is in a turn; it is not replaced without the word that "
                "the turn may be interrupted. Nothing was archived. Start again naming "
                "the interruption, or retire it first with retire_child."
            ),
        )
    subagents = host_port().running_subagents(config, holder)
    if subagents > 0:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Agent {holder} has {subagents} running provider subagent(s); replacing "
                "it archives it and cancels them, so it is not replaced without the word "
                "that its work may be interrupted. Nothing was archived. Start again "
                "naming the interruption, or retire it first with retire_child."
            ),
        )


def require_step_up_archive_idle(
    config: McpRuntimeConfig, receipt: dict[str, Any], launch_call: dict[str, Any]
) -> None:
    """Renew the predecessor's idle proof immediately before a saved call archives it.

    Reservation is not a live-state lease: a retry or a receipt recovered from history
    must read again, even when a preceding archive was reported as settled.
    """
    holder = launch_call.get("archiveAgentId")
    if not receipt.get("stepUp") or not isinstance(holder, str) or not holder:
        return
    reading = host_port().read_seat(config, holder)
    if not reading.reachable:
        raise HostUnreachableRefusal(
            f"The Paseo runtime cannot be reached, so step-up predecessor agent {holder} "
            "cannot be read; nothing was started or archived. "
            f"Retry the same request when the host is reachable. {reading.unreachable_reason}"
        )
    if reading.found and not reading.archived:
        _require_step_up_idle(config, reading, holder, _Replacement(step_up=True))


def _require_step_up_idle(
    config: McpRuntimeConfig,
    reading: AgentReading,
    holder: str,
    replacement: _Replacement,
) -> None:
    if not replacement.step_up:
        return
    if reading.pending_permission:
        raise HTTPException(
            status_code=409,
            detail=f"Agent {holder} is busy: permission prompt {reading.pending_permission}. Resolve this prompt in the dashboard, then start again; nothing was archived.",
        )
    if reading.turn_active or reading.lifecycle == "running":
        raise HTTPException(
            status_code=409,
            detail=f"Agent {holder} is busy in a turn; step-up never interrupts it. Start again after its turn; nothing was archived.",
        )
    # MIK-R190 rule 4: a holder that works only by its own running subagents is busy
    # too — archiving it cancels them, and a step-up never interrupts.
    subagents = host_port().running_subagents(config, holder)
    if subagents > 0:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Agent {holder} is busy: {subagents} running provider subagent(s). "
                "A step-up never interrupts work; start again when they have finished, "
                "or retire it first with retire_child and the word that its work may be "
                "interrupted. Nothing was archived."
            ),
        )


def _replacement_intent(caller: str, replacement: _Replacement) -> Retirement:
    request_id = replacement.request_id
    reason = (
        f"replaced by a new start (request {request_id}) authorized by {caller}"
        if request_id
        else f"replaced by a new start authorized by {caller}"
    )
    return Retirement(
        caller,
        replacement.started_by.agent_id if replacement.started_by is not None else None,
        reason,
        f"Replaced by {caller}: {reason}.",
        request_id,
    )


def _refresh_execution(
    config: McpRuntimeConfig,
    path: Path,
    receipt: dict[str, Any],
) -> dict[str, Any]:
    """Read the execution's agent once and report the row that applies.

    An execution for which the runtime confirmed no agent has nothing to read and is returned as
    saved: a ``rejected`` launch created none, and a launch that is still unresolved is settled
    only by a retry of its saved call.
    """

    reading = read_execution_agent(config, receipt)
    return apply_execution_reading(path, receipt, reading)


def read_execution_agent(config: McpRuntimeConfig, receipt: dict[str, Any]) -> AgentReading | None:
    from agents_remember.cli.pipeline.seat_store import (  # noqa: PLC0415
        is_guided_pipeline_receipt,
    )

    if is_guided_pipeline_receipt(receipt):
        return None
    agent_id = _recorded_agent_id(receipt)
    return host_port().read_seat(config, agent_id) if agent_id is not None else None


def apply_execution_reading(
    path: Path, receipt: dict[str, Any], reading: AgentReading | None
) -> dict[str, Any]:
    from agents_remember.cli.pipeline.seat_store import (  # noqa: PLC0415
        is_guided_pipeline_receipt,
    )
    from agents_remember.cli.pipeline.worker_lifecycle import (  # noqa: PLC0415
        reconcile_running_pipeline_receipt,
    )

    if reading is None and is_guided_pipeline_receipt(receipt):
        settled = reconcile_running_pipeline_receipt(path, receipt)
        return _public_execution(settled)
    return _public_execution(receipt) if reading is None else _apply_reading(path, receipt, reading)


def _recorded_agent_id(receipt: dict[str, Any]) -> str | None:
    """The id of the agent the runtime confirmed for this execution, if it confirmed one."""

    reference = receipt.get("execution")
    if isinstance(reference, dict) and host_port().owns_execution(reference):
        agent_id = reference.get("agentId")
        if isinstance(agent_id, str) and agent_id:
            return agent_id
    return None


def _host_closure(reading: AgentReading) -> HostClosure | None:
    if reading.reachable:
        if reading.archived:
            return "archived"
        if not reading.found:
            return "gone"
    return None


def _apply_reading(path: Path, receipt: dict[str, Any], reading: AgentReading) -> dict[str, Any]:
    """Write what the matching row says into the receipt and return the public execution."""

    if not reading.reachable:
        return {
            **_public_execution(receipt),
            "hostUnreachable": True,
            "hostUnreachableReason": reading.unreachable_reason,
        }
    with exclusive_file_lock(path, "role execution receipt"):
        current = _read_receipt(path)
        if current is None or current.get("requestId") != receipt.get("requestId"):
            return _public_execution(receipt)
        receipt.clear()
        receipt.update(current)
        if isinstance(current.get("retiredBy"), dict):
            return _public_execution(current)
        if _archived_or_gone(reading):
            return _observe_host_archive(path, receipt, reading)
        return _apply_status_row(path, receipt, reading)


def _archived_or_gone(reading: AgentReading) -> bool:
    return reading.reachable and (reading.archived or not reading.found)


def _observe_host_archive(
    path: Path, receipt: dict[str, Any], reading: AgentReading
) -> dict[str, Any]:
    if receipt.get("retireIntent") is not None or _leaf_is_closing(receipt):
        return {**_public_execution(receipt), "canRevive": False}
    detail = "archived" if reading.found else "the host has no such agent"
    if receipt.get("status") == "held":
        detail = "The holder is archived or gone; the seat is free."
    update = settle_retirement(
        path,
        receipt,
        Retirement("host", None, "host archive", detail),
        host_state=_host_closure(reading),
    )
    return _public_execution(update.receipt)


def _apply_status_row(path: Path, receipt: dict[str, Any], reading: AgentReading) -> dict[str, Any]:
    if str(receipt.get("status")) == "held":
        # A host idle reading does not open a held seat or replace its saved handover.
        return _public_execution(receipt)
    refusal = receipt.get("resumeRefused")
    row = host_port().status_row(
        reading,
        str(receipt.get("status")),
        refusal.get("reason") if isinstance(refusal, dict) else None,
    )
    before = {field: receipt.get(field) for field in _ROW_FIELDS}
    if row.status is not None:
        receipt["status"] = row.status
    if row.detail is not None:
        receipt["detail"] = row.detail
    if row.can_revive is not None:
        receipt["canRevive"] = row.can_revive
    if row.summary is not None:
        receipt["result"] = {"summary": row.summary}
    if reading.found and not reading.session_closed:
        # The session is open again, so an earlier refusal to resume it no longer describes it.
        receipt.pop("resumeRefused", None)
    changed = before != {field: receipt.get(field) for field in _ROW_FIELDS}
    if changed:
        now = _now_iso()
        receipt["updatedAt"] = now
        closed_now = before["status"] != receipt["status"] or before["result"] != receipt.get(
            "result"
        )
        if closed_now and receipt["status"] in _CLOSED_STATUSES:
            receipt["terminalObservedAt"] = now
        _write_receipt(path, receipt)
    return _public_execution(receipt)


def _revive_agent(
    config: McpRuntimeConfig, path: Path, receipt: dict[str, Any], agent_id: str
) -> JSONResponse:
    """Resume the recorded agent's closed session, then report it by the row that applies.

    The agent is read first, so that only a session the table calls revivable is resumed: an open
    session is left alone and answered with the refreshed execution.
    """

    reading = host_port().read_seat(config, agent_id)
    status = _apply_reading(path, receipt, reading)
    if status.get("hostUnreachable") is True:
        raise HostUnreachableRefusal(
            "The Paseo runtime cannot be reached, so the agent was not revived and the "
            f"execution is unchanged. {status['hostUnreachableReason']}"
        )
    if status["canRevive"] is not True:
        if reading.found and not reading.archived and not reading.session_closed:
            return JSONResponse(status)
        raise HTTPException(
            status_code=409,
            detail=f"This execution cannot be revived: {status.get('detail')}.",
        )
    outcome = resume_role_agent(config, receipt)
    if not outcome.reading.reachable:
        # The read above was answered and its row is written; whether the runtime resumed the
        # session is not known.
        raise HostUnreachableRefusal(
            "The agent's state was read, but the resume was not confirmed; refresh to see the "
            f"agent's state. {outcome.reading.unreachable_reason}"
        )
    if outcome.refusal is not None:
        # The runtime cannot resume this agent. A new agent comes only from a new Start.
        now = _now_iso()
        receipt.update(
            status="failed",
            detail=outcome.refusal,
            canRevive=False,
            resumeRefused={"reason": outcome.refusal, "at": now},
            terminalObservedAt=now,
            updatedAt=now,
        )
        _write_receipt(path, receipt)
        return JSONResponse(_public_execution(receipt))
    if outcome.resumed:
        receipt["revivedAt"] = _now_iso()
        _write_receipt(path, receipt)
    return JSONResponse(_apply_reading(path, receipt, outcome.reading))
