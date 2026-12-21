"""Held-message drain answer builders for ``role_message`` (extracted from ``paseo_role_tools``)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from agents_remember.application.role_capsules.refusal_references import with_refusal_reference
from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.paseo_role_caller import sender_line
from agents_remember.cli.paseo_role_recipients import _archived
from agents_remember.cli.paseo_role_wait import SentMessage, wait_for_turn
from agents_remember.cli.provider_limit_drain import provider_limit_hold
from agents_remember.cli.role_deferred_held import opened_held_seat_answer
from agents_remember.cli.role_held_messages import (
    _read_store_counts,
    apply_drain_to_receipt,
    sender_terminal_lines,
)
from agents_remember.cli.role_held_store import HeldSeatClosed, HeldSeatRef
from agents_remember.cli.role_launch_receipts import _read_receipt
from agents_remember.cli.role_message_delivery import _Recipient, _Refused
from agents_remember.controlplane.held_store_layout import store_path_for
from agents_remember.kernel.primitives.control_vocabulary import PROVIDER_LIMIT_REASON
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.role_agents import MAX_WAIT_SECONDS, RoleMessageCall

_OPENING_HOLD_REASONS = frozenset({"held-seat-unopened", "start-unfinished"})


@dataclass(frozen=True, slots=True)
class _MessageSend:
    """One message send: who sends what to whom, and what the sender takes along."""

    config: McpRuntimeConfig
    call: RoleMessageCall
    sender: StartingAgent
    recipient: _Recipient
    located: tuple[Path, dict[str, Any], str] | None
    withdrawn: str | None
    collection: dict[str, Any] | None
    filed: dict[str, Any] | None = None
    stable_message_id: str | None = None


def name_replacement(result: dict[str, Any], taken: str | None) -> None:
    """Name a replaced running turn plainly."""
    if taken == "replaced":
        result["taken"] = "replaced"
        result["warning"] = (
            "The Paseo runtime replaced the recipient's running turn to take the message: the "
            "message is delivered, and that turn did not continue because it was cancelled."
        )


def drain_ended_ids(drain: dict[str, Any]) -> set[str]:
    ended_ids = drain.get("endedIds")
    if isinstance(ended_ids, list):
        return {mid for mid in ended_ids if isinstance(mid, str) and mid}
    return {
        row["id"]
        for row in drain.get("ended", ())
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }


def live_drain_agent_id(drain: dict[str, Any], fallback: str) -> str:
    live = drain.get("liveAgentId")
    if isinstance(live, str) and live:
        return live
    execution = drain.get("execution")
    if isinstance(execution, dict):
        exec_id = execution.get("agentId")
        if isinstance(exec_id, str) and exec_id:
            return exec_id
    return fallback


def normalize_migrated_reason(
    reason: str,
    original_agent_id: str,
    live_agent_id: str,
    *,
    receipt_status: str | None = None,
) -> str:
    if (
        live_agent_id != original_agent_id or receipt_status == "running"
    ) and reason in _OPENING_HOLD_REASONS:
        return "recipient-in-turn"
    return reason


def receipt_status_of(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        current = _read_receipt(path)
    except HTTPException:
        return None
    status = current.get("status") if isinstance(current, dict) else None
    return status if isinstance(status, str) else None


def _unapplied_delivery_answer(
    send: _MessageSend,
    taken: dict[str, Any],
    *,
    live_agent_id: str,
    detail: str,
) -> dict[str, Any]:
    warning = (
        f"The host accepted this message for agent {live_agent_id} (do not resend), "
        "but updating the recipient's launch receipt did not complete."
    )
    answer = held_answer(
        send,
        taken,
        reason="receipt-update-failed",
        permission=None,
        detail=detail or warning,
        live_agent_id=live_agent_id,
    )
    answer["detail"] = warning + (f" Host detail: {detail}" if detail else "")
    answer["warning"] = warning
    return answer


def _refuse_pipeline_open_failed(
    send: _MessageSend, drain: dict[str, Any], ref: HeldSeatRef, live_id: str
) -> None:
    from agents_remember.cli.pipeline.seat_store import (  # noqa: PLC0415
        is_guided_pipeline_receipt,
    )

    receipt = getattr(send.recipient, "receipt", None)
    if not isinstance(receipt, dict):
        try:
            receipt = _read_receipt(ref.receipt_path)
        except HTTPException:
            receipt = None
    if is_guided_pipeline_receipt(receipt):
        raise _Refused(
            "host-unreachable",
            str(drain.get("detail") or "Failed to open held guided-pipeline Curator seat."),
            "Inspect the leaf Curator receipt and replace or retry the launch.",
            recipientAgentId=live_id,
        )


def answer_finished_hold(
    send: _MessageSend, taken: dict[str, Any], drain: dict[str, Any], ref: HeldSeatRef
) -> dict[str, Any] | None:
    outcome = drain.get("outcome")
    live_id = live_drain_agent_id(drain, send.recipient.agent_id)
    apply_ref = HeldSeatRef(
        ref.receipt_path, ref.request_id, live_id, ref.workspace, ref.generation
    )
    applied = apply_drain_to_receipt(ref.receipt_path, drain, expected=apply_ref)
    if outcome in {"delivered", "opened", "partially-delivered"}:
        mine = taken.get("heldMessageId")
        delivered_mine = isinstance(mine, str) and mine in drain_ended_ids(drain)
        if not applied and delivered_mine:
            return _unapplied_delivery_answer(
                send, taken, live_agent_id=live_id, detail=str(drain.get("detail") or "")
            )
        if delivered_mine:
            return held_then_delivered(send, taken, drain, live_agent_id=live_id)
        partial = held_partial_progress(
            send,
            taken,
            drain,
            live_agent_id=live_id,
            reason="recipient-in-turn" if outcome == "opened" else "still-held",
        )
        if not applied:
            partial["warning"] = (
                "The drain updated the host, but updating the recipient's launch receipt did not complete."
            )
        return partial
    if outcome == "seat-lost":
        raise _Refused(
            "seat-lost",
            str(
                drain.get("detail")
                or f"The held seat for agent {live_id} could not open; its waiting messages ended as not delivered."
            ),
            with_refusal_reference(
                "Start a fresh seat before messaging this role again.",
                "role-message-recipient-archived",
            ),
            recipientAgentId=live_id,
        )
    if outcome in {"recipient-gone", "recipient-archived"}:
        raise _archived(live_id)
    if outcome == "open-failed":
        _refuse_pipeline_open_failed(send, drain, ref, live_id)
    if outcome == "recipient-generation-closed":
        raise HeldSeatClosed(ref.agent_id, "generation-changed")
    if outcome == "permission-pending" and send.call.wait:
        return held_wait_permission(send, drain, live_agent_id=live_id)
    return None


def _trigger_delivery(drain: dict[str, Any], taken: dict[str, Any]) -> dict[str, Any]:
    deliveries = [
        delivery for delivery in drain.get("deliveries", []) if isinstance(delivery, dict)
    ]
    mine = taken.get("heldMessageId")
    for delivery in deliveries:
        if mine in (delivery.get("ids") or []):
            return delivery
    return deliveries[-1] if deliveries else {}


def held_partial_progress(
    send: _MessageSend,
    taken: dict[str, Any],
    drain: dict[str, Any],
    *,
    live_agent_id: str | None = None,
    reason: str = "still-held",
) -> dict[str, Any]:
    located = send.located
    assert located is not None, "held for a recipient without a store"
    target_id = live_agent_id or send.recipient.agent_id
    mine, total = _read_store_counts(located[2], target_id, send.sender.agent_id)
    fresh = {**taken, "waitingMine": mine, "waitingTotal": total}
    permission = drain.get("permission")
    return held_answer(
        send,
        fresh,
        reason=reason,
        permission=permission if isinstance(permission, str) else None,
        detail=str(drain.get("detail") or ""),
        live_agent_id=target_id,
    )


def held_then_delivered(
    send: _MessageSend,
    taken: dict[str, Any],
    drain: dict[str, Any],
    *,
    live_agent_id: str | None = None,
) -> dict[str, Any]:
    target_id = live_agent_id or send.recipient.agent_id
    line = sender_line(send.sender)
    taken_word: Any = None
    turn_id: Any = None
    message_id: Any = None
    result: dict[str, Any]
    if drain.get("outcome") == "opened":
        result = opened_held_seat_answer(drain, target_id, line)
    else:
        delivery = _trigger_delivery(drain, taken)
        taken_word = delivery.get("taken")
        turn_id = delivery.get("turnId")
        message_id = delivery.get("messageId")
        result = {
            "ok": True,
            "status": "accepted",
            "detail": str(
                drain.get("detail") or "The held messages were delivered in one delivery."
            ),
            "recipientAgentId": target_id,
            "senderLine": line,
            "taken": "steered" if taken_word == "steered" else "started",
        }
        name_replacement(result, taken_word)
    if send.collection is not None:
        result["reportCollection"] = send.collection
    if send.withdrawn is not None:
        result["withdrawnHeldMessageId"] = send.withdrawn
    if (
        send.call.wait
        and drain.get("outcome") in {"delivered", "partially-delivered"}
        and isinstance(message_id, str)
    ):
        result.update(
            wait_for_turn(
                send.config,
                SentMessage(
                    target_id,
                    message_id,
                    turn_id if isinstance(turn_id, str) else None,
                    steered=taken_word == "steered",
                ),
                min(max(1, send.call.timeout_seconds), MAX_WAIT_SECONDS),
            )
        )
    return result


def held_wait_permission(
    send: _MessageSend,
    drain: dict[str, Any],
    *,
    live_agent_id: str | None = None,
) -> dict[str, Any]:
    target_id = live_agent_id or send.recipient.agent_id
    name = drain.get("permission")
    permission = name if isinstance(name, str) and name else "a tool"
    result: dict[str, Any] = {
        "ok": True,
        "status": "permission-pending",
        "detail": (
            f"Agent {target_id} waits for a permission decision: {permission}. "
            "The message stays held and is delivered when the prompt is answered; "
            "the reply is read later."
        ),
        "recipientAgentId": target_id,
        "senderLine": sender_line(send.sender),
        "permission": permission,
    }
    if send.collection is not None:
        result["reportCollection"] = send.collection
    if send.withdrawn is not None:
        result["withdrawnHeldMessageId"] = send.withdrawn
    located = send.located
    assert located is not None, "held for a recipient without a store"
    result.update(held_readback(located[0], send.sender.agent_id))
    return result


def held_answer(  # noqa: PLR0913 -- carries held-take fields and migrated target id
    send: _MessageSend,
    taken: dict[str, Any],
    *,
    reason: str,
    permission: str | None,
    detail: str,
    live_agent_id: str | None = None,
) -> dict[str, Any]:
    target_id = live_agent_id or send.recipient.agent_id
    reason = normalize_migrated_reason(reason, send.recipient.agent_id, target_id)
    why = {
        "held-seat-unopened": "the seat is held and takes its first turn with its first message",
        "held-behind-waiting": "earlier messages still wait for the recipient",
        "start-unfinished": "the recipient's start has not finished",
        "permission-pending": "the recipient waits for a permission decision",
        "recipient-in-turn": "the recipient is in a turn the host cannot write into",
        "host-unreachable": "the Paseo runtime did not answer; the message is held, not lost",
        PROVIDER_LIMIT_REASON: "the recipient's provider usage limit holds it",
    }.get(reason, detail or reason)
    if reason == "permission-pending":
        if permission and permission != "a tool":
            why = f"the recipient waits for a permission decision ({permission})"
        else:
            why = "the recipient waits for a permission decision (not supplied)"
            permission = None
    result: dict[str, Any] = {
        "ok": True,
        "status": "held",
        "detail": (
            f"The message is held for agent {target_id}: {why}. It is delivered "
            "when the recipient can be written to, in the order it was taken; nothing has "
            "to be sent again." + (f" The last delivery attempt said: {detail}" if detail else "")
        ),
        "recipientAgentId": target_id,
        "senderLine": sender_line(send.sender),
        "heldReason": reason,
        "heldMessageId": taken.get("heldMessageId"),
        "waitingMine": taken.get("waitingMine"),
        "waitingTotal": taken.get("waitingTotal"),
    }
    if send.filed is not None:
        result["messageFile"] = send.filed["path"]
        result["messageFileSha256"] = send.filed["sha256"]
    result["permission"] = permission if permission else None
    if reason == PROVIDER_LIMIT_REASON:
        limit = provider_limit_hold(send.config, target_id)
        result["limitedUntil"] = taken.get("limitedUntil") or (
            limit["limitedUntil"] if limit is not None else None
        )
        if limit is not None:
            result["detail"] = f"{result['detail']} {limit['detail']}"
    if send.withdrawn is not None:
        result["withdrawnHeldMessageId"] = send.withdrawn
    if send.collection is not None:
        result["reportCollection"] = send.collection
    located = send.located
    assert located is not None, "held for a recipient without a store"
    result.update(held_readback(located[0], send.sender.agent_id))
    result["waitingMine"] = taken.get("waitingMine")
    result["waitingTotal"] = taken.get("waitingTotal")
    return result


def held_readback(path: Path | None, sender_agent_id: str) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        current = _read_receipt(path)
    except HTTPException:
        return {}
    if current is None:
        return {}
    recent = sender_terminal_lines(current, sender_agent_id)
    return {"recentTerminal": recent} if recent else {}


def answer_post_drain_hold(  # noqa: PLR0913 -- maps post-drain held take to answer
    send: _MessageSend,
    taken: dict[str, Any],
    drain: dict[str, Any],
    ref: HeldSeatRef,
    *,
    reason: str,
    permission: str | None,
    detail: str,
) -> dict[str, Any]:
    """Answer a post-drain hold, checking finished delivery first and normalizing migrated waits."""
    progress = answer_finished_hold(send, taken, drain, ref)
    if progress is not None:
        return progress
    outcome = str(drain.get("outcome") or "")
    drain_permission = drain.get("permission")
    final_reason = (
        reason if outcome in {"still-held", "drain-failed", "nothing-waiting"} else outcome
    )
    if final_reason == "permission-pending" and reason == "permission-pending":
        final_permission = permission
    else:
        final_permission = drain_permission if isinstance(drain_permission, str) else permission
    live_id = live_drain_agent_id(drain, send.recipient.agent_id)
    fresh_status = receipt_status_of(ref.receipt_path)
    final_reason = normalize_migrated_reason(
        final_reason, send.recipient.agent_id, live_id, receipt_status=fresh_status
    )
    held_taken = taken
    located = send.located
    if located is not None and (
        live_id != send.recipient.agent_id
        or (
            fresh_status == "running"
            and reason in _OPENING_HOLD_REASONS
            and store_path_for(located[2], live_id).exists()
        )
    ):
        mine_count, total_count = _read_store_counts(located[2], live_id, send.sender.agent_id)
        held_taken = {**taken, "waitingMine": mine_count, "waitingTotal": total_count}
    return held_answer(
        send,
        held_taken,
        reason=final_reason,
        permission=final_permission,
        detail=str(drain.get("detail") or "") or detail,
        live_agent_id=live_id,
    )


def held_refusal(error: HeldSeatClosed) -> _Refused:
    return _Refused(
        "recipient-archived",
        str(error),
        with_refusal_reference(
            "Address the current role execution.",
            "role-message-recipient-archived",
        ),
        recipientAgentId=error.agent_id,
    )
