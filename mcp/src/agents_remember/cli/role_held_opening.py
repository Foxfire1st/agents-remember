"""Open a held seat with its stored handover and waiting messages in one turn (MIK-R100 rule 4).

Extracted from ``role_held_messages`` so the held-seat creation/opening path and its
concurrent-close fence live in one focused owner while keeping ``role_held_messages``
under the file-size budget.
"""

from __future__ import annotations

from typing import Any

from agents_remember.cli.role_activity import publish_receipt_role_agent
from agents_remember.cli.role_deferred_held import (
    is_deferred_held_receipt,
    retried_outcome_agent_id,
)
from agents_remember.cli.role_held_messages import (
    _END_NOT_DELIVERED,
    _confirmed,
    _DrainBatch,
    _end_batch,
)
from agents_remember.cli.role_held_migration import (
    commit_held_seat_opening,
    finish_migration_post_work,
    record_pending_retry_agent,
)
from agents_remember.cli.role_held_reconcile import expire_held_open_claim
from agents_remember.cli.role_held_store import (
    PENDING_RETRY,
    PENDING_RETRY_AGENT_ID,
    HeldSeatClosed,
    _release_claim,
    open_held_store,
)
from agents_remember.cli.role_launch_confirmation import (
    held_seat_lost_settlement,
    is_held_seat_lost,
    run_confirmed_launch,
)
from agents_remember.cli.role_launch_receipts import (
    _leaf_before_create,
    _leaf_is_closing,
    _read_receipt,
    _refuse_closing_launch,
    _restore_launch_handover,
    _write_receipt,
)
from agents_remember.cli.role_opening_offload import prepare_held_opening_batch
from agents_remember.controlplane.held_store_layout import combined_text
from agents_remember.kernel.agentic_settings import AgenticSettingsError
from agents_remember.models.role_identity import LEAF_ROLES
from agents_remember.models.role_launch import LaunchExecutionPolicy, LaunchOutcome


def _run_held_open_call(
    batch: _DrainBatch, call: dict[str, Any], policy: LaunchExecutionPolicy
) -> Any:
    """Run the held opening call, fencing leaf seats against a concurrent close."""

    if batch.receipt.get("role") not in LEAF_ROLES:
        return run_confirmed_launch(batch.config, call, guard=None, execution=policy)
    outcome = run_confirmed_launch(
        batch.config,
        call,
        guard=lambda: _leaf_before_create(batch.path, batch.receipt, opening_held=True),
        execution=policy,
    )
    current = _read_receipt(batch.path)
    if current is not None and _leaf_is_closing(current):
        _refuse_closing_launch(
            batch.config,
            batch.path,
            batch.receipt,
            creation_returned=outcome.kind == "created" or outcome.lost_agent_id is not None,
            retried_agent_id=retried_outcome_agent_id(outcome, current),
        )
        raise HeldSeatClosed(batch.agent_id, "closed")
    return outcome


def _clear_open_pending_if_unretried(batch: _DrainBatch, outcome: LaunchOutcome) -> bool:
    """Clear ``heldOpenPending`` only when no retry or confirmed host seat exists; else keep fence."""
    has_live_or_retry = (
        outcome.binding_confirmation is not None or outcome.effective_launch_call is not None
    )
    with open_held_store(batch.ref) as transaction:
        current = transaction.receipt
        retry_id = current.get(PENDING_RETRY_AGENT_ID)
        if has_live_or_retry or (isinstance(retry_id, str) and retry_id):
            return False
        current.pop("heldOpenPending", None)
        current.pop(PENDING_RETRY_AGENT_ID, None)
        current.pop(PENDING_RETRY, None)
        _write_receipt(batch.path, current)
        return True


def _settle_lost_held_seat(batch: _DrainBatch, outcome: LaunchOutcome) -> dict[str, Any]:
    detail, updates, remove_fields, extras = held_seat_lost_settlement(outcome)
    if outcome.lost_agent_id:
        updates["pendingArchiveAgentId"] = outcome.lost_agent_id
    ended = _end_batch(
        batch,
        "rejected",
        receipt_updates=updates,
        remove_receipt_fields=(
            *remove_fields,
            "heldOpenPending",
            PENDING_RETRY_AGENT_ID,
            PENDING_RETRY,
        ),
    )
    return {
        "outcome": "seat-lost",
        "appliedToReceipt": True,
        "detail": detail,
        "ended": ended,
        "endedIds": [str(row["id"]) for row in ended if isinstance(row, dict)],
        "how": _END_NOT_DELIVERED,
        **extras,
    }


def _prepare_opening_call(
    batch: _DrainBatch, messages: list[dict[str, Any]]
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    launch_call = batch.receipt.get("replayRequest")
    opening = batch.receipt.get("heldOpeningPrompt")
    if not isinstance(launch_call, dict) or not isinstance(opening, str) or not opening:
        _release_claim(batch.ref, batch.claim)
        return None, {
            "outcome": "cannot-open",
            "detail": "The held seat kept no launch call or opening handover.",
        }
    try:
        with open_held_store(batch.ref):
            _restore_launch_handover(batch.path, batch.receipt, launch_call)
    except HeldSeatClosed:
        raise
    except ValueError as error:
        _release_claim(batch.ref, batch.claim)
        return None, {"outcome": "cannot-open", "detail": str(error)}
    try:
        bounded_batch = prepare_held_opening_batch(
            batch.config, batch.receipt, combined_text(messages)
        )
    except (AgenticSettingsError, OSError, ValueError) as error:
        _release_claim(batch.ref, batch.claim)
        return None, {"outcome": "open-failed", "detail": f"The held seat stays held: {error}"}
    from agents_remember.cli.product_start_message import (  # noqa: PLC0415 - sends through the role tools, which import role_held_messages
        held_seat_opening,
    )

    product = held_seat_opening(batch.config, batch.path, batch.receipt)
    opening_text = "\n\n".join(filter(None, (opening, product, bounded_batch)))
    agent_call = {**(launch_call.get("agent") or {}), "prompt": opening_text}
    if "parentAgentId" in agent_call:
        agent_call["allowMissingParent"] = True
    return {**launch_call, "agent": agent_call}, None


def open_held_seat(batch: _DrainBatch) -> dict[str, Any]:
    """Give a held seat its handover and its waiting messages in one turn (rule 4)."""
    from agents_remember.cli.role_pipeline_intake import (  # noqa: PLC0415
        open_held_pipeline_seat,
    )
    from agents_remember.cli.role_pipeline_seat import (  # noqa: PLC0415
        is_guided_pipeline_receipt,
    )

    if is_guided_pipeline_receipt(batch.receipt):
        return open_held_pipeline_seat(batch)
    return _open_host_held_seat(batch)


def _open_host_held_seat(batch: _DrainBatch) -> dict[str, Any]:
    messages = _confirmed(batch)
    call, error_result = _prepare_opening_call(batch, messages)
    if call is None:
        assert error_result is not None
        return error_result
    publish_receipt_role_agent(batch.config, batch.receipt)

    def _on_retry_agent(agent_id: str) -> None:
        record_pending_retry_agent(batch.ref, agent_id, claim=batch.claim)
        publish_receipt_role_agent(batch.config, {**batch.receipt, "agentId": agent_id})

    policy = LaunchExecutionPolicy(
        mode="create" if is_deferred_held_receipt(batch.receipt) else "open-held",
        on_retry_agent=_on_retry_agent,
    )
    outcome = _run_held_open_call(batch, call, policy)
    if outcome.kind == "created":
        result, post_work = commit_held_seat_opening(
            batch.ref,
            claim=batch.claim,
            delivered_ids={str(row["id"]) for row in messages},
            outcome=outcome,
        )
        finish_migration_post_work(batch.config, post_work)
        return result
    if is_held_seat_lost(outcome):
        return _settle_lost_held_seat(batch, outcome)
    if outcome.kind == "no-answer" or not _clear_open_pending_if_unretried(batch, outcome):
        expire_held_open_claim(batch.ref, batch.claim)
    else:
        _release_claim(batch.ref, batch.claim)
    return {
        "outcome": "open-failed",
        "detail": f"The held seat stays held: {outcome.message}",
    }
