"""Durable terminal failure notifications, candidate-handoff delivery, and recovery facade.

Composes message formatting, crash-after-uncertain-transport proof verification, idempotent
intent draining, and pre-PID spawn-failure notification over ``role_pipeline_delivery_state``
and ``role_pipeline_recovery_index`` while exposing one stable CLI import surface.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agents_remember.cli.product_messages import (
    ProductMessage,
    product_message_limit,
    send_product_message,
)
from agents_remember.cli.role_activity import unpublish_receipt_role_agent
from agents_remember.cli.role_pipeline_delivery_state import (
    DELIVERY_STATES,
    NON_RETRYABLE_STATES,
    PURPOSE_CANDIDATE_HANDOFF,
    PURPOSE_TERMINAL_FAILURE,
    DeliveryIdentity,
    FailureIntentSpec,
    IntentOutcomeUpdate,
    ResolvedRecipient,
    attach_candidate_handoff_intent,
    attach_terminal_failure_intents,
    deterministic_delivery_id,
    has_master_enclosure,
    is_closing_receipt,
    is_standalone_pipeline_receipt,
    receipt_report_path,
    resolve_live_manager_recipient,
    resolve_live_reviewer_recipient,
    reviewer_is_waiting_on_curator,
    same_live_pipeline_execution,
    suppress_pending_deliveries_for_replacement,
    sync_receipt_delivery_summary,
)
from agents_remember.cli.role_pipeline_recovery_index import (
    PipelineRecoveryAdapter,
    forget_pipeline_recovery_path,
    pipeline_recovery_ports,
    rebuild_pipeline_recovery_index,
    receipt_needs_recovery,
    recover_pipeline_seats_tick,
    recovery_index_path,
    register_pipeline_recovery_path,
)
from agents_remember.cli.role_pipeline_seat import is_guided_pipeline_receipt
from agents_remember.controlplane.held_store_layout import (
    read_waiting_rows,
    sender_terminal_lines,
)
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import host_port

IN_FLIGHT_UNCERTAIN_SECONDS = 15.0


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _sanitize_summary(text: str, *, max_chars: int = 240) -> str:
    single = " ".join(str(text or "").split())
    return single if len(single) <= max_chars else single[: max_chars - 3].rstrip() + "..."


def _first_str(*values: Any, default: str = "") -> str:
    for value in values:
        if isinstance(value, str) and value:
            return value
    return default


def _extract_failure_notice_fields(
    receipt: Mapping[str, Any], intent: Mapping[str, Any]
) -> dict[str, Any]:
    spec = receipt.get("pipelineLaunchSpec") or {}
    outcome = receipt.get("pipelineOutcome") or {}
    stop_reason = _first_str(intent.get("stopReason"), receipt.get("stopReason"), default="failed")
    choices = receipt.get("choices")
    model_choice = choices.get("model") if isinstance(choices, Mapping) else None
    observed_raw = model_choice.get("observedValue") if isinstance(model_choice, Mapping) else None
    return {
        "leaf_id": _first_str(spec.get("leafId"), default="unknown-leaf"),
        "agent_id": _first_str(receipt.get("agentId")),
        "request_id": _first_str(receipt.get("requestId")),
        "repair_round": int(intent.get("repairRound") or receipt.get("repairRound") or 1),
        "profile": _first_str(
            receipt.get("pipelineProfile"), spec.get("profileName"), default="unknown"
        ),
        "observed_model": _first_str(observed_raw, spec.get("profileModel"), default="unknown"),
        "stop_reason": stop_reason,
        "internal_reason": _first_str(intent.get("internalReason"), default=stop_reason),
        "last_stage": _first_str(
            intent.get("lastStage"), outcome.get("lastStage"), default="unknown"
        ),
        "detail": _sanitize_summary(_first_str(intent.get("detail"), receipt.get("detail"))),
        "evidence_flushed": outcome.get("evidenceFlushed"),
        "inner_archived": outcome.get("innerSeatsArchived"),
        "report_path": _first_str(
            intent.get("reportPath"), receipt_report_path(receipt), default="none"
        ),
        "stderr_log": _first_str(receipt.get("runnerStderrLog"), default="none"),
        "role": _first_str(intent.get("recipientRole"), default="manager"),
    }


def _compose_failure_notice(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    intent: Mapping[str, Any],
    recipient_receipt: dict[str, Any],
) -> tuple[str, str]:
    f = _extract_failure_notice_fields(receipt, intent)
    unstructured = (
        f["stop_reason"] == "unstructured_review_directives"
        or f["internal_reason"] == "unstructured_review_directives"
    )
    if f["role"] == "reviewer":
        guidance = (
            "No candidate produced — remaining findings lack typed RepairDirectives; "
            "record typed RepairDirectives on each remaining finding or coordinate a "
            "hosted Curator step_up via Manager."
            if unstructured
            else "No candidate produced — stop waiting."
        )
    else:
        directive_opt = (
            "have Reviewer record typed RepairDirectives on remaining findings, or "
            if unstructured
            else ""
        )
        guidance = (
            f"Recovery options: {directive_opt}run role_start(role='curator', step_up='<reason>') "
            f"to step up, or replace with replacesAgentId={f['agent_id']}. "
            "No automatic review or step_up was triggered."
        )
    full_body = (
        f"Guided-pipeline Curator failed on {f['leaf_id']} (round {f['repair_round']}):\n"
        f"- Curator agentId: {f['agent_id']}\n"
        f"- requestId: {f['request_id']}\n"
        f"- profile / observed model: {f['profile']} / {f['observed_model']}\n"
        f"- stopReason / internalReason: {f['stop_reason']} / {f['internal_reason']}\n"
        f"- lastStage: {f['last_stage']}\n"
        f"- cleanup: evidenceFlushed={f['evidence_flushed']}, "
        f"innerSeatsArchived={f['inner_archived']}\n"
        f"- detail: {f['detail']}\n"
        f"- report: {f['report_path']}\n"
        f"- stderrLog: {f['stderr_log']}\n"
        f"- action: {guidance}"
    )
    compact = (
        f"Curator pipeline failed on {f['leaf_id']} (round {f['repair_round']}, "
        f"agent {f['agent_id']}, req {f['request_id']}, {f['profile']}/{f['observed_model']}): "
        f"stop={f['stop_reason']} (internal={f['internal_reason']}, stage={f['last_stage']}, "
        f"flushed={f['evidence_flushed']}, innerArchived={f['inner_archived']}). {f['detail']} "
        f"Report: {f['report_path']} | Log: {f['stderr_log']}. {guidance}"
    )
    limit = product_message_limit(config, recipient_receipt)
    if len(compact) <= limit:
        return compact, full_body
    short = (
        f"Curator pipeline failed on {f['leaf_id']} (r{f['repair_round']}, "
        f"{f['stop_reason']}/{f['internal_reason']}, agent {f['agent_id'][:8]}): {guidance}"
    )
    if len(short) > limit:
        short = short[: max(1, limit - 3)].rstrip() + "..."
    return short, full_body


PIPELINE_RETRY_BACKOFF_SECONDS: tuple[int, ...] = (15, 30, 60, 120, 300)
_CONFIRMED_DELIVERED_HOW = frozenset({"delivered", "delivered-as-trigger"})
_IN_FLIGHT_LOCK = threading.Lock()
_IN_FLIGHT_INTENTS: set[tuple[str, str]] = set()


@contextlib.contextmanager
def _claim_local_intent_slot(receipt_path: Path, intent_key: str) -> Iterator[bool]:
    slot = (receipt_path.resolve().as_posix(), intent_key)
    with _IN_FLIGHT_LOCK:
        if slot in _IN_FLIGHT_INTENTS:
            acquired = False
        else:
            _IN_FLIGHT_INTENTS.add(slot)
            acquired = True
    try:
        yield acquired
    finally:
        if acquired:
            with _IN_FLIGHT_LOCK:
                _IN_FLIGHT_INTENTS.discard(slot)


def _next_retry_backoff(intent: Mapping[str, Any]) -> tuple[str, int]:
    prior = int(intent.get("backoffCount") or 0)
    delay = PIPELINE_RETRY_BACKOFF_SECONDS[min(prior, len(PIPELINE_RETRY_BACKOFF_SECONDS) - 1)]
    next_at = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat().replace("+00:00", "Z")
    return next_at, prior + 1


def _intent_is_due(intent: Mapping[str, Any], now: datetime) -> bool:
    next_dt = _parse_iso(intent.get("nextAttemptAt"))
    return next_dt is None or next_dt <= now


def _check_held_store_proof(
    recipient: ResolvedRecipient, delivery_id: str
) -> tuple[str | None, str | None, str]:
    assert recipient.agent_id is not None and recipient.receipt is not None
    workspace = (recipient.receipt.get("workspace") or {}).get("path")
    if not isinstance(workspace, str) or not workspace:
        return None, None, ""
    rows, complete = read_waiting_rows(workspace, recipient.agent_id)
    for row in rows:
        if row.get("id") == delivery_id:
            row_reason = str(row.get("reason") or "")
            state = "permission-pending" if row_reason == "permission-pending" else "held"
            return state, str(row.get("id") or delivery_id), f"Already {state} in recipient store."
    if not complete:
        return (
            "uncertain",
            None,
            "Recipient held store unreadable; keeping explicit uncertainty debt.",
        )
    return None, None, ""


def _check_uncertain_delivery_proof(
    config: McpRuntimeConfig,
    recipient: ResolvedRecipient,
    delivery_id: str,
    sender_agent_id: str,
) -> tuple[str | None, str | None, str]:
    """Check held store, terminal lines, and host proof before retrying an uncertain send."""
    assert recipient.agent_id is not None and recipient.receipt is not None
    held_proof = _check_held_store_proof(recipient, delivery_id)
    if held_proof[0] is not None:
        return held_proof
    for line in sender_terminal_lines(recipient.receipt, sender_agent_id):
        if line.get("messageId") == delivery_id:
            how = str(line.get("how") or "")
            if how in _CONFIRMED_DELIVERED_HOW:
                return "accepted", None, f"Confirmed delivered via held store ({how})."
            return (
                "pending",
                None,
                f"Prior held attempt ended without delivery ({how}); eligible for retry.",
            )
    try:
        present = host_port().seat_has_message(config, recipient.agent_id, delivery_id)
    except Exception as error:
        return (
            "uncertain",
            None,
            f"Host proof check unavailable ({error}); keeping uncertainty debt.",
        )
    return (
        ("accepted", None, "Confirmed present on recipient host seat.")
        if present
        else (None, None, "")
    )


def _pid_is_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _find_intent(receipt: Mapping[str, Any], intent_key: str) -> dict[str, Any] | None:
    for item in receipt.get("pipelineDeliveries") or ():
        if isinstance(item, dict) and item.get("intentKey") == intent_key:
            return item
    return None


def _claim_intent_for_transport(
    receipt_path: Path,
    snapshot: Mapping[str, Any],
    intent_key: str,
    recipient_id: str,
    delivery_id: str,
) -> tuple[str, dict[str, Any] | None]:
    """Bind deterministic deliveryId and claim transport atomically under receipt lock."""
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    with exclusive_file_lock(receipt_path, "role execution receipt"):
        if not receipt_path.is_file():
            return "skip", None
        latest = json.loads(receipt_path.read_text(encoding="utf-8"))
        if not same_live_pipeline_execution(latest, snapshot):
            return "skip", None
        intent = _find_intent(latest, intent_key)
        if intent is None or intent.get("state") in NON_RETRYABLE_STATES:
            return "skip", None
        if intent.get("state") == "uncertain" and intent.get("deliveryId") == delivery_id:
            started = _parse_iso(intent.get("attemptStartedAt"))
            attempt_pid = intent.get("attemptPid")
            if (
                started is not None
                and (datetime.now(UTC) - started).total_seconds() < IN_FLIGHT_UNCERTAIN_SECONDS
                and attempt_pid != os.getpid()
                and _pid_is_alive(attempt_pid)
            ):
                return "skip", None
            return "check_proof", dict(intent)
        now = _now_iso()
        intent["recipientAgentId"] = recipient_id
        intent["deliveryId"] = delivery_id
        intent["state"] = "uncertain"
        intent["attemptStartedAt"] = now
        intent["attemptPid"] = os.getpid()
        intent["attempts"] = int(intent.get("attempts") or 0) + 1
        intent["updatedAt"] = now
        sync_receipt_delivery_summary(latest)
        _write_receipt(receipt_path, latest)
        return "send", dict(intent)


def _mark_intent_sending_after_proof(
    receipt_path: Path,
    snapshot: Mapping[str, Any],
    intent_key: str,
    recipient_id: str,
    delivery_id: str,
) -> bool:
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    with exclusive_file_lock(receipt_path, "role execution receipt"):
        if not receipt_path.is_file():
            return False
        latest = json.loads(receipt_path.read_text(encoding="utf-8"))
        if not same_live_pipeline_execution(latest, snapshot):
            return False
        intent = _find_intent(latest, intent_key)
        if intent is None or intent.get("state") in NON_RETRYABLE_STATES:
            return False
        now = _now_iso()
        intent["recipientAgentId"] = recipient_id
        intent["deliveryId"] = delivery_id
        intent["state"] = "uncertain"
        intent["attemptStartedAt"] = now
        intent["attemptPid"] = os.getpid()
        intent["attempts"] = int(intent.get("attempts") or 0) + 1
        intent["updatedAt"] = now
        _write_receipt(receipt_path, latest)
        return True


def _apply_intent_update(intent: dict[str, Any], update: IntentOutcomeUpdate) -> None:
    intent["state"] = update.state
    intent["detail"] = update.detail
    if update.recipient_id is not None:
        intent["recipientAgentId"] = update.recipient_id
    elif update.state == "pending":
        intent["recipientAgentId"] = None
        intent["deliveryId"] = None
    if update.delivery_id is not None:
        intent["deliveryId"] = update.delivery_id
    if update.held_message_id is not None:
        intent["heldMessageId"] = update.held_message_id
    if update.reporting_manager_id is not None:
        intent["reportingManagerAgentId"] = update.reporting_manager_id
    if update.state in {"pending", "uncertain"} and update.next_attempt_at is not None:
        intent["nextAttemptAt"] = update.next_attempt_at
        if update.backoff_count is not None:
            intent["backoffCount"] = update.backoff_count
    elif update.state not in {"pending", "uncertain"}:
        intent.pop("nextAttemptAt", None)


def _record_intent_outcome(
    receipt_path: Path,
    snapshot: Mapping[str, Any],
    intent_key: str,
    update: IntentOutcomeUpdate,
) -> dict[str, Any] | None:
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    with exclusive_file_lock(receipt_path, "role execution receipt"):
        if not receipt_path.is_file():
            return None
        latest = json.loads(receipt_path.read_text(encoding="utf-8"))
        if not same_live_pipeline_execution(latest, snapshot):
            return None
        intent = _find_intent(latest, intent_key)
        if intent is None or intent.get("state") in NON_RETRYABLE_STATES:
            return latest
        _apply_intent_update(intent, update)
        intent["updatedAt"] = _now_iso()
        latest["updatedAt"] = intent["updatedAt"]
        sync_receipt_delivery_summary(latest)
        _write_receipt(receipt_path, latest)
        recorded = dict(latest)
        intent_copy = dict(intent)
    from agents_remember.cli.role_pipeline_chat import (  # noqa: PLC0415
        emit_journal_event_for_receipt,
    )

    emit_journal_event_for_receipt(
        recorded,
        "delivery_updated",
        recipientRole=str(intent_copy.get("recipientRole") or ""),
        purpose=str(intent_copy.get("purpose") or ""),
        deliveryState=update.state,
        detail=update.detail,
    )
    return recorded


def _resolve_recipient_for_intent(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    intent: Mapping[str, Any],
) -> ResolvedRecipient:
    if intent.get("recipientRole") == "manager":
        return resolve_live_manager_recipient(config, receipt)
    return resolve_live_reviewer_recipient(
        config,
        receipt,
        allow_held_seat=(intent.get("purpose") == PURPOSE_CANDIDATE_HANDOFF),
    )


def _send_candidate_handoff(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    intent: Mapping[str, Any],
    delivery_id: str | None,
    candidate_sender: Any = None,
) -> tuple[str, str, str | None]:
    from agents_remember.cli.role_pipeline_intake import (  # noqa: PLC0415
        CandidateArtifacts,
        deliver_candidate_artifacts_to_reviewer,
    )
    from agents_remember.cli.role_pipeline_intake import (  # noqa: PLC0415
        deliver_candidate_to_reviewer as default_sender,
    )

    code_tree = str(intent.get("codeTree") or "")
    memory_tree = str(intent.get("memoryTree") or "")
    report_path = str(intent.get("reportPath") or "")
    if candidate_sender is not None and candidate_sender is not default_sender:
        answer = candidate_sender(
            config, receipt, code_tree=code_tree, memory_tree=memory_tree, report_path=report_path
        )
    else:
        answer = deliver_candidate_artifacts_to_reviewer(
            config,
            receipt,
            CandidateArtifacts(code_tree, memory_tree, report_path, message_id=delivery_id),
        )
    dstate = str(answer.get("deliveryState") or "pending")
    reason = str((answer.get("pendingDelivery") or {}).get("reason") or f"Delivery state={dstate}")
    held_id = answer.get("heldMessageId")
    held_str = str(held_id) if isinstance(held_id, str) and held_id else None
    mapping = {
        "delivered": ("accepted", "Candidate delivered to Reviewer.", None),
        "not-applicable": ("settled", "not-applicable", None),
        "queued": ("held", reason, held_str),
        "permission-pending": ("permission-pending", reason, held_str),
        "uncertain": ("uncertain", reason, None),
    }
    return mapping.get(dstate, ("pending", reason, None))


def _send_failure_notice(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    intent: Mapping[str, Any],
    recipient: ResolvedRecipient,
    delivery_id: str,
) -> tuple[str, str, str | None]:
    assert (
        recipient.agent_id is not None
        and recipient.receipt_path is not None
        and recipient.receipt is not None
    )
    leaf_id = str((receipt.get("pipelineLaunchSpec") or {}).get("leafId") or "")
    text, body = _compose_failure_notice(config, receipt, intent, recipient.receipt)
    answer = send_product_message(
        config,
        ProductMessage(
            recipient_agent_id=recipient.agent_id,
            receipt_path=recipient.receipt_path,
            receipt=recipient.receipt,
            leaf=leaf_id,
            text=text,
            body=body,
            message_id=delivery_id,
            suppress_undelivered_on_transient=True,
        ),
    )
    return _classify_product_answer(answer, recipient_role=str(intent.get("recipientRole") or ""))


def _classify_product_answer(
    answer: Mapping[str, Any], *, recipient_role: str
) -> tuple[str, str, str | None]:
    status = str(answer.get("status") or "")
    detail = str(answer.get("detail") or f"Product message answered {status!r}.")
    held_id = answer.get("heldMessageId")
    held_str = str(held_id) if isinstance(held_id, str) and held_id else None
    if status == "held" and str(answer.get("heldReason") or "") == "permission-pending":
        return "permission-pending", detail, held_str
    direct = {
        "accepted": ("accepted", detail, None),
        "held": ("held", detail, held_str),
        "permission-pending": ("permission-pending", detail, held_str),
    }
    if status in direct:
        return direct[status]
    refusal = str(answer.get("refusal") or "")
    if refusal in {"recipient-archived", "recipient-not-found", "seat-lost"}:
        if recipient_role == "manager":
            return (
                "pending",
                f"Manager seat unavailable ({refusal}); awaiting live replacement.",
                None,
            )
        return "settled", f"Reviewer seat closed ({refusal}); no waiting Reviewer to notify.", None
    if refusal in {"host-unreachable", "recipient-busy"}:
        return "pending", detail, None
    return "refused", detail, None


def _handle_unresolved_recipient(
    config: McpRuntimeConfig,
    receipt_path: Path,
    snapshot: Mapping[str, Any],
    intent: Mapping[str, Any],
    recipient: ResolvedRecipient,
) -> dict[str, Any] | None:
    intent_key = str(intent["intentKey"])
    purpose = str(intent.get("purpose") or "")
    role = str(intent.get("recipientRole") or "")
    if (
        purpose == PURPOSE_TERMINAL_FAILURE
        and role == "reviewer"
        and recipient.state
        in {
            "missing",
            "unopened",
        }
    ):
        return _record_intent_outcome(
            receipt_path,
            snapshot,
            intent_key,
            IntentOutcomeUpdate(
                state="settled", detail=recipient.detail or "No active waiting Reviewer seat."
            ),
        )
    next_at, backoff_count = _next_retry_backoff(intent)
    if purpose == PURPOSE_CANDIDATE_HANDOFF and recipient.state == "missing":
        if is_standalone_pipeline_receipt(snapshot):
            return _record_intent_outcome(
                receipt_path,
                snapshot,
                intent_key,
                IntentOutcomeUpdate(state="settled", detail="not-applicable"),
            )
        mgr = resolve_live_manager_recipient(config, snapshot)
        return _record_intent_outcome(
            receipt_path,
            snapshot,
            intent_key,
            IntentOutcomeUpdate(
                state="pending",
                detail=recipient.detail,
                reporting_manager_id=mgr.agent_id if mgr.state == "live" else None,
                next_attempt_at=next_at,
                backoff_count=backoff_count,
            ),
        )
    return _record_intent_outcome(
        receipt_path,
        snapshot,
        intent_key,
        IntentOutcomeUpdate(
            state="pending",
            detail=recipient.detail or f"{role} recipient unavailable ({recipient.state}).",
            next_attempt_at=next_at,
            backoff_count=backoff_count,
        ),
    )


@dataclass(frozen=True, slots=True)
class _IntentTransport:
    config: McpRuntimeConfig
    receipt_path: Path
    snapshot: Mapping[str, Any]
    recipient: ResolvedRecipient
    delivery_id: str


def _settle_uncertain_before_resend(
    tx: _IntentTransport, intent: Mapping[str, Any]
) -> tuple[bool, dict[str, Any] | None]:
    intent_key = str(intent["intentKey"])
    recipient_id = str(tx.recipient.agent_id or "")
    sender_id = (
        str(tx.snapshot.get("agentId") or "")
        if intent.get("purpose") == PURPOSE_CANDIDATE_HANDOFF
        else "agents-remember"
    )
    proof_state, held_id, proof_detail = _check_uncertain_delivery_proof(
        tx.config, tx.recipient, tx.delivery_id, sender_id
    )
    if proof_state is not None:
        next_at, backoff = (
            _next_retry_backoff(intent) if proof_state in {"pending", "uncertain"} else (None, None)
        )
        outcome = _record_intent_outcome(
            tx.receipt_path,
            tx.snapshot,
            intent_key,
            IntentOutcomeUpdate(
                state=proof_state,
                detail=proof_detail,
                recipient_id=recipient_id if proof_state != "pending" else None,
                delivery_id=tx.delivery_id if proof_state != "pending" else None,
                held_message_id=held_id,
                next_attempt_at=next_at,
                backoff_count=backoff,
            ),
        )
        return False, outcome
    can_send = _mark_intent_sending_after_proof(
        tx.receipt_path, tx.snapshot, intent_key, recipient_id, tx.delivery_id
    )
    return can_send, None


def _dispatch_claimed_intent(
    tx: _IntentTransport, claimed: Mapping[str, Any], *, candidate_sender: Any = None
) -> tuple[str, str, str | None]:
    try:
        if claimed.get("purpose") == PURPOSE_CANDIDATE_HANDOFF:
            return _send_candidate_handoff(
                tx.config,
                tx.snapshot,
                claimed,
                tx.delivery_id,
                candidate_sender=candidate_sender,
            )
        return _send_failure_notice(tx.config, tx.snapshot, claimed, tx.recipient, tx.delivery_id)
    except Exception as error:
        return "uncertain", f"Transport error: {error}", None


def _intent_delivery_id(
    snapshot: Mapping[str, Any], intent: Mapping[str, Any], recipient_id: str
) -> str:
    return deterministic_delivery_id(
        DeliveryIdentity(
            agent_id=_first_str(snapshot.get("agentId")),
            request_id=_first_str(snapshot.get("requestId")),
            repair_round=int(intent.get("repairRound") or snapshot.get("repairRound") or 1),
            purpose=_first_str(intent.get("purpose")),
            recipient_role=_first_str(intent.get("recipientRole")),
            recipient_id=recipient_id,
        )
    )


def _drain_single_intent(
    config: McpRuntimeConfig,
    receipt_path: Path,
    snapshot: Mapping[str, Any],
    intent: Mapping[str, Any],
    *,
    candidate_sender: Any = None,
) -> dict[str, Any] | None:
    from agents_remember.cli.role_pipeline_intake import (  # noqa: PLC0415
        deliver_candidate_to_reviewer as default_sender,
    )

    intent_key = str(intent["intentKey"])
    custom_handoff = (
        intent.get("purpose") == PURPOSE_CANDIDATE_HANDOFF
        and candidate_sender is not None
        and candidate_sender is not default_sender
    )
    recipient = _resolve_recipient_for_intent(config, snapshot, intent)
    if not custom_handoff and (recipient.state != "live" or recipient.agent_id is None):
        return _handle_unresolved_recipient(config, receipt_path, snapshot, intent, recipient)
    recipient_id = recipient.agent_id or "custom-reviewer"
    delivery_id = _intent_delivery_id(snapshot, intent, recipient_id)
    with _claim_local_intent_slot(receipt_path, intent_key) as local_ok:
        if not local_ok:
            return None
        action, claimed = _claim_intent_for_transport(
            receipt_path, snapshot, intent_key, recipient_id, delivery_id
        )
        if action == "skip" or claimed is None:
            return None
        tx = _IntentTransport(config, receipt_path, snapshot, recipient, delivery_id)
        if action == "check_proof" and not custom_handoff:
            proceed, settled = _settle_uncertain_before_resend(tx, intent)
            if not proceed:
                return settled
        state, detail, held_id = _dispatch_claimed_intent(
            tx, claimed, candidate_sender=candidate_sender
        )
        next_at, backoff = (
            _next_retry_backoff(claimed) if state in {"pending", "uncertain"} else (None, None)
        )
        return _record_intent_outcome(
            receipt_path,
            snapshot,
            intent_key,
            IntentOutcomeUpdate(
                state=state,
                detail=detail,
                recipient_id=recipient_id if state != "pending" else None,
                delivery_id=delivery_id if state != "pending" else None,
                held_message_id=held_id,
                next_attempt_at=next_at,
                backoff_count=backoff,
            ),
        )


def _load_drainable_snapshot(
    config: McpRuntimeConfig,
    receipt_path: Path,
    expected_receipt: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if not receipt_path.is_file():
        return None
    try:
        snapshot = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(snapshot, dict)
        or not is_guided_pipeline_receipt(snapshot)
        or is_closing_receipt(snapshot)
        or isinstance(snapshot.get("retiredBy"), dict)
    ):
        forget_pipeline_recovery_path(config.coordination_root, receipt_path)
        return None
    if expected_receipt is not None and not same_live_pipeline_execution(
        snapshot, expected_receipt
    ):
        return None
    return snapshot


def _actionable_round_intents(
    snapshot: Mapping[str, Any], *, respect_backoff: bool
) -> list[dict[str, Any]]:
    repair_round = int(snapshot.get("repairRound") or 1)
    now = datetime.now(UTC)
    return [
        dict(item)
        for item in (snapshot.get("pipelineDeliveries") or ())
        if isinstance(item, Mapping)
        and int(item.get("repairRound") or 1) == repair_round
        and item.get("state") in {"pending", "uncertain"}
        and (not respect_backoff or _intent_is_due(item, now))
    ]


def drain_pipeline_delivery_intents(
    config: McpRuntimeConfig,
    receipt_path: Path,
    *,
    expected_receipt: Mapping[str, Any] | None = None,
    candidate_sender: Any = None,
    from_tick: bool = False,
) -> dict[str, Any] | None:
    """Drain actionable delivery intents for one live pipeline receipt without holding locks."""
    snapshot = _load_drainable_snapshot(config, receipt_path, expected_receipt)
    if snapshot is None:
        return None
    latest: dict[str, Any] = snapshot
    for intent in _actionable_round_intents(snapshot, respect_backoff=from_tick):
        updated = _drain_single_intent(
            config, receipt_path, snapshot, intent, candidate_sender=candidate_sender
        )
        if updated is not None:
            latest = updated
    if not from_tick:
        if not receipt_needs_recovery(latest):
            forget_pipeline_recovery_path(config.coordination_root, receipt_path)
        else:
            register_pipeline_recovery_path(config.coordination_root, receipt_path, latest)
    return latest


def reconcile_authority_mismatch_receipt(
    config: McpRuntimeConfig,
    receipt_path: Path,
) -> dict[str, Any] | None:
    """Trusted supervisor reconciliation for child-reported ``authority_mismatch`` failures."""
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    with exclusive_file_lock(receipt_path, "role execution receipt"):
        if not receipt_path.is_file():
            return None
        latest = json.loads(receipt_path.read_text(encoding="utf-8"))
        if (
            not isinstance(latest, dict)
            or not is_guided_pipeline_receipt(latest)
            or is_closing_receipt(latest)
            or isinstance(latest.get("retiredBy"), dict)
            or latest.get("status") != "failed"
            or latest.get("stopReason") != "authority_mismatch"
            or latest.get("supervisorReconcilePending") is not True
        ):
            return None
        attach_terminal_failure_intents(
            latest,
            FailureIntentSpec(
                stop_reason="authority_mismatch",
                internal_reason="authority_mismatch",
                last_stage="authority",
                detail=str(latest.get("detail") or "Execution authority check failed."),
            ),
        )
        latest["supervisorReconcilePending"] = False
        latest["updatedAt"] = _now_iso()
        _write_receipt(receipt_path, latest)
        unpublish_receipt_role_agent(config, str(latest.get("agentId") or ""))
        return latest


def commit_and_notify_spawn_failure(
    config: McpRuntimeConfig,
    receipt_path: Path,
    expected_receipt: Mapping[str, Any],
    *,
    detail: str,
) -> dict[str, Any] | None:
    """Atomically settle a pre-PID spawn failure under lock, unpublish, and notify owners."""
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    committed: dict[str, Any] | None = None
    with exclusive_file_lock(receipt_path, "role execution receipt"):
        if receipt_path.is_file():
            latest = json.loads(receipt_path.read_text(encoding="utf-8"))
            if same_live_pipeline_execution(latest, expected_receipt, require_starting=True):
                now = _now_iso()
                latest["status"] = "failed"
                latest["stopReason"] = "spawn_failed"
                latest["detail"] = detail
                latest["updatedAt"] = now
                latest["terminalObservedAt"] = now
                latest["pipelineOutcome"] = {
                    "status": "failed",
                    "stopReason": "spawn_failed",
                    "detail": detail,
                    "computationOk": False,
                    "evidenceFlushed": False,
                    "innerSeatsArchived": True,
                    "handoffDelivered": False,
                    "pendingDelivery": None,
                }
                attach_terminal_failure_intents(
                    latest,
                    FailureIntentSpec(
                        stop_reason="spawn_failed",
                        internal_reason="spawn_failed",
                        last_stage="spawn",
                        detail=detail,
                    ),
                )
                _write_receipt(receipt_path, latest)
                unpublish_receipt_role_agent(config, str(latest.get("agentId") or ""))
                committed = latest
    if committed is None:
        return None
    if receipt_needs_recovery(committed):
        register_pipeline_recovery_path(config.coordination_root, receipt_path, committed)
    with contextlib.suppress(Exception):
        return drain_pipeline_delivery_intents(config, receipt_path, expected_receipt=committed)
    return committed


__all__ = [
    "DELIVERY_STATES",
    "PURPOSE_CANDIDATE_HANDOFF",
    "PURPOSE_TERMINAL_FAILURE",
    "DeliveryIdentity",
    "FailureIntentSpec",
    "IntentOutcomeUpdate",
    "PipelineRecoveryAdapter",
    "ResolvedRecipient",
    "attach_candidate_handoff_intent",
    "attach_terminal_failure_intents",
    "commit_and_notify_spawn_failure",
    "deterministic_delivery_id",
    "drain_pipeline_delivery_intents",
    "forget_pipeline_recovery_path",
    "has_master_enclosure",
    "is_standalone_pipeline_receipt",
    "pipeline_recovery_ports",
    "rebuild_pipeline_recovery_index",
    "reconcile_authority_mismatch_receipt",
    "recover_pipeline_seats_tick",
    "recovery_index_path",
    "register_pipeline_recovery_path",
    "resolve_live_manager_recipient",
    "resolve_live_reviewer_recipient",
    "reviewer_is_waiting_on_curator",
    "same_live_pipeline_execution",
    "suppress_pending_deliveries_for_replacement",
]
