"""Publish a host launch outcome, including recoverable empty step-up seats."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.responses import JSONResponse

from agents_remember.cli import role_launch_receipts as receipts
from agents_remember.cli.role_held_migration import commit_retried_launch_migration
from agents_remember.cli.role_held_store import (
    PENDING_RETRY,
    PENDING_RETRY_AGENT_ID,
    HeldSeatRef,
    MigrationPostWork,
    held_seat_ref,
    settle_held_store,
)
from agents_remember.cli.role_launch_confirmation import BINDING_CONFIRMATION_FAILED_CODE
from agents_remember.kernel.primitives.control_vocabulary import REPLAY_AGENT_MISSING
from agents_remember.models.host.port import host_port
from agents_remember.models.role_launch import LaunchOutcome


def _effective_agent_id(call: dict[str, Any], fallback: str) -> str:
    agent = call.get("agent")
    if isinstance(agent, dict) and isinstance(agent.get("agentId"), str) and agent["agentId"]:
        return agent["agentId"]
    return fallback


def _apply_confirmation_fields(
    receipt: dict[str, Any],
    outcome: LaunchOutcome,
    *,
    effective_call: dict[str, Any] | None = None,
    switch_agent: bool = True,
) -> None:
    if outcome.binding_confirmation is not None:
        receipt["bindingConfirmation"] = outcome.binding_confirmation
    call_for_apply = outcome.effective_launch_call or effective_call
    if switch_agent and call_for_apply is not None:
        agent = call_for_apply.get("agent")
        if isinstance(agent, dict) and isinstance(agent.get("agentId"), str):
            receipt["agentId"] = agent["agentId"]
        receipt.update(host_port().applied_launch(call_for_apply))


def _created_outcome(
    old_ref: HeldSeatRef,
    receipt: dict[str, Any],
    effective_call: dict[str, Any],
    outcome: LaunchOutcome,
    *,
    post_work: list[MigrationPostWork] | None = None,
) -> JSONResponse:
    effective_id = _effective_agent_id(effective_call, old_ref.agent_id)
    _apply_confirmation_fields(
        receipt,
        outcome,
        effective_call=effective_call if effective_id != old_ref.agent_id else None,
        switch_agent=True,
    )
    if isinstance(receipt.get("toolServer"), dict):
        loaded = receipts.second_copy_loaded(receipt)
        receipt["secondCopyLoaded"] = loaded
        second_copy = receipts.second_copy_warning(receipt) if loaded else None
        if second_copy:
            receipt["warning"] = " ".join(filter(None, (receipt.get("warning"), second_copy)))
    receipt["execution"] = outcome.execution
    receipt["agent"] = outcome.applied
    if outcome.workspace_preparation in {"created", "found", "opened"}:
        receipt.setdefault("preparation", {})["workspace"] = outcome.workspace_preparation
    receipts._observe_launch_choices(receipt, outcome.applied)
    if outcome.warning:
        receipt["warning"] = " ".join(filter(None, (receipt.get("warning"), outcome.warning)))
    agent_call = effective_call.get("agent")
    held = receipt.get("heldSeat") is True and (
        not isinstance(agent_call, dict) or "prompt" not in agent_call
    )
    receipt.update(
        status="held" if held else "running",
        hostAgentExists=True,
        detail=(
            "The Paseo runtime created the role agent without a first message; the seat is held and takes its first turn with the first message addressed to it."
            if held
            else "The Paseo runtime created the role agent; AR acceptance remains with its owner."
        ),
        updatedAt=receipts._now_iso(),
    )
    if held:
        receipt["replayRequest"] = effective_call
    else:
        receipt.pop("replayRequest", None)
    migrated = commit_retried_launch_migration(old_ref, receipt)
    if post_work is not None:
        post_work.append(migrated)
    return JSONResponse(receipts._public_execution(receipt))


def publish_launch_outcome(
    path: Path,
    receipt: dict[str, Any],
    launch_call: dict[str, Any],
    outcome: LaunchOutcome,
    *,
    post_work: list[MigrationPostWork] | None = None,
) -> JSONResponse:
    old_ref = held_seat_ref(path, receipt)
    _record_predecessor_debt(receipt, launch_call, outcome)
    effective_call = outcome.effective_launch_call or launch_call
    effective_id = _effective_agent_id(effective_call, old_ref.agent_id)
    if outcome.kind == "created":
        return _created_outcome(old_ref, receipt, effective_call, outcome, post_work=post_work)
    if outcome.kind == "refused":
        _apply_confirmation_fields(receipt, outcome, switch_agent=False)
        return _refused_outcome(path, receipt, outcome, old_ref=old_ref)
    _apply_confirmation_fields(receipt, outcome, switch_agent=False)
    if outcome.effective_launch_call is not None:
        receipt["replayRequest"] = outcome.effective_launch_call
        if effective_id != old_ref.agent_id:
            receipt[PENDING_RETRY_AGENT_ID] = effective_id
            receipt[PENDING_RETRY] = {"agentId": effective_id, "generation": old_ref.generation}
    receipt.update(
        status="unknown",
        detail=f"The launch has no usable answer ({outcome.code}): {outcome.message} Retry this same request to repeat the saved call under the same agent id.",
        updatedAt=receipts._now_iso(),
    )
    receipts._write_receipt(path, receipt)
    return JSONResponse(receipts._public_execution(receipt), status_code=202)


def _record_predecessor_debt(
    receipt: dict[str, Any], launch_call: dict[str, Any], outcome: LaunchOutcome
) -> None:
    predecessor = launch_call.get("archiveAgentId")
    if not isinstance(predecessor, str):
        return
    if not outcome.predecessor_settled:
        receipt["pendingArchiveAgentId"] = predecessor
    elif receipt.get("pendingArchiveAgentId") == predecessor:
        receipt.pop("pendingArchiveAgentId")


def _settle_refused_retry_debt(receipt: dict[str, Any], outcome: LaunchOutcome) -> bool:
    """Fold unsettled ``pendingRetryAgentId`` into the 2-target archive ceiling before popping."""
    pending_retry = receipt.get(PENDING_RETRY_AGENT_ID)
    if not isinstance(pending_retry, str) or not pending_retry:
        return True
    confirmation = outcome.binding_confirmation or receipt.get("bindingConfirmation")
    archived_ids = (
        set(confirmation.get("archivedAgentIds", ()))
        if isinstance(confirmation, dict) and isinstance(confirmation.get("archivedAgentIds"), list)
        else set()
    )
    if pending_retry == outcome.lost_agent_id or pending_retry in archived_ids:
        return True
    existing_pending = receipt.get("pendingArchiveAgentId")
    if not existing_pending or existing_pending in {pending_retry, receipt.get("agentId")}:
        receipt["pendingArchiveAgentId"] = pending_retry
        return True
    # Attempt 1's agentId was archived prior to retry minting; track {predecessor, retry} <= 2.
    receipt["agentId"] = pending_retry
    return True


def _refused_outcome(
    path: Path,
    receipt: dict[str, Any],
    outcome: LaunchOutcome,
    *,
    old_ref: HeldSeatRef | None = None,
) -> JSONResponse:
    if outcome.lost_agent_id:
        receipt["pendingArchiveAgentId"] = outcome.lost_agent_id
    can_pop_retry = _settle_refused_retry_debt(receipt, outcome)
    has_owed_agent = outcome.lost_agent_id is not None or bool(
        receipt.get("pendingArchiveAgentId")
        or (not can_pop_retry and receipt.get(PENDING_RETRY_AGENT_ID))
    )
    native_replay_missing = outcome.code == REPLAY_AGENT_MISSING
    retry_step_up = (
        bool(receipt.get("stepUp"))
        and not outcome.lost_agent_id
        and outcome.predecessor_settled
        and not native_replay_missing
        and outcome.code != BINDING_CONFIRMATION_FAILED_CODE
    )
    if outcome.code == BINDING_CONFIRMATION_FAILED_CODE and not outcome.lost_agent_id:
        detail = str(outcome.message or "Seat identity confirmation failed.")
    elif outcome.lost_agent_id:
        detail = (
            "The agent of this launch never got its first message and the Paseo runtime cannot open its session again, so this launch is closed. "
            + f"{receipts._lost_agent_advice(receipt, outcome.lost_agent_id)} {outcome.message}"
        )
    else:
        detail = f"The Paseo runtime refused the launch; no agent exists under the minted agent id. {outcome.message}"
    if retry_step_up:
        detail += " The step-up seat is empty; repeat this same call to start it."
    receipt.update(
        status="rejected",
        hostAgentExists=has_owed_agent,
        detail=detail,
        updatedAt=receipts._now_iso(),
    )
    remove_list: list[str] = []
    if can_pop_retry:
        receipt.pop(PENDING_RETRY_AGENT_ID, None)
        receipt.pop(PENDING_RETRY, None)
        remove_list.extend((PENDING_RETRY_AGENT_ID, PENDING_RETRY))
    if not retry_step_up:
        receipt.pop("replayRequest", None)
        remove_list.append("replayRequest")
    settle_held_store(
        old_ref or held_seat_ref(path, receipt),
        receipt_updates=receipt,
        remove_receipt_fields=tuple(remove_list),
    )
    return JSONResponse(
        receipts._public_execution(receipt), status_code=409 if native_replay_missing else 502
    )
