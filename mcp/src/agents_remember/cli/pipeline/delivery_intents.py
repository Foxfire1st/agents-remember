"""Durable pipeline delivery intent drain, 3-source uncertain proofs, and failure reconciliation.

Drains pending and uncertain candidate-handoff and terminal-failure notification intents
using deterministic UUIDv5 delivery IDs, in-process slot locking, and three-source proof
checks (held store, sender terminal lines, host seat lookup) without ever holding receipt
locks across transport. All receipt mutations route exclusively through ``PipelineSeatStore``.
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from collections.abc import Generator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agents_remember.cli.pipeline.delivery_handoff import (
    CandidateSender,
    ResolvedRecipient,
    deliver_candidate_to_reviewer,
    resolve_live_manager_recipient,
    resolve_live_reviewer_recipient,
    send_candidate_handoff,
    send_failure_notice,
)
from agents_remember.cli.pipeline.delivery_ledger import (
    NON_RETRYABLE_STATES,
    PURPOSE_CANDIDATE_HANDOFF,
    PURPOSE_TERMINAL_FAILURE,
    DeliveryIdentity,
    DeliveryLedger,
    FailureIntentSpec,
    IntentOutcomeUpdate,
    attach_terminal_failure_intents,
    deterministic_delivery_id,
    is_standalone_pipeline_receipt,
)
from agents_remember.cli.pipeline.observer_journal import emit_journal_event_for_receipt
from agents_remember.cli.pipeline.seat_store import (
    PipelineSeatStore,
    SeatIdentityGuard,
    first_str,
    is_closing_receipt,
    is_guided_pipeline_receipt,
    now_iso,
    parse_iso,
)
from agents_remember.cli.role_activity import unpublish_receipt_role_agent
from agents_remember.controlplane.held_store_layout import read_waiting_rows, sender_terminal_lines
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import host_port

IN_FLIGHT_UNCERTAIN_SECONDS = 15.0
PIPELINE_RETRY_BACKOFF_SECONDS: tuple[int, ...] = (15, 30, 60, 120, 300)
_CONFIRMED_DELIVERED_HOW = frozenset({"delivered", "delivered-as-trigger"})
_IN_FLIGHT_LOCK = threading.Lock()
_IN_FLIGHT_INTENTS: dict[tuple[str, str], float] = {}


@dataclass(frozen=True, slots=True)
class _IntentTransport:
    config: McpRuntimeConfig
    receipt_path: Path
    snapshot: Mapping[str, Any]
    recipient: ResolvedRecipient
    delivery_id: str


@dataclass(frozen=True, slots=True)
class _OutcomeCommitOpts:
    preserve_uncertain: bool = False
    expected_claim: Mapping[str, Any] | None = None


@contextlib.contextmanager
def _claim_local_intent_slot(receipt_path: Path, intent_key: str) -> Generator[bool]:
    slot = (receipt_path.resolve().as_posix(), intent_key)
    with _IN_FLIGHT_LOCK:
        acquired = slot not in _IN_FLIGHT_INTENTS
        if acquired:
            _IN_FLIGHT_INTENTS[slot] = time.monotonic()
    try:
        yield acquired
    finally:
        if acquired:
            with _IN_FLIGHT_LOCK:
                _IN_FLIGHT_INTENTS.pop(slot, None)


def _next_retry_backoff(intent: Mapping[str, Any]) -> tuple[str, int]:
    prior = int(intent.get("backoffCount") or 0)
    delay = PIPELINE_RETRY_BACKOFF_SECONDS[min(prior, len(PIPELINE_RETRY_BACKOFF_SECONDS) - 1)]
    next_at = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat().replace("+00:00", "Z")
    return next_at, prior + 1


def _pid_is_alive(pid: object) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _in_flight_other_process(intent: Mapping[str, Any]) -> bool:
    started = parse_iso(intent.get("attemptStartedAt"))
    attempt_pid = intent.get("attemptPid")
    return (
        started is not None
        and (datetime.now(UTC) - started).total_seconds() < IN_FLIGHT_UNCERTAIN_SECONDS
        and attempt_pid != os.getpid()
        and _pid_is_alive(attempt_pid)
    )


def _delivery_notice_key(intent: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(
        str(intent.get(k) or "")
        for k in ("state", "recipientAgentId", "deliveryId", "heldMessageId", "detail")
    )


def _should_emit_delivery_journal(prior: Mapping[str, Any], updated: Mapping[str, Any]) -> bool:
    first_notice = (
        prior.get("nextAttemptAt") is None
        and not int(prior.get("attempts") or 0)
        and not int(prior.get("backoffCount") or 0)
    )
    return first_notice or _delivery_notice_key(prior) != _delivery_notice_key(updated)


def _check_uncertain_delivery_proof(
    config: McpRuntimeConfig,
    recipient: ResolvedRecipient,
    delivery_id: str,
    sender_agent_id: str,
) -> tuple[str | None, str | None, str]:
    """Check held store, terminal lines, and host proof before retrying an uncertain send."""
    assert recipient.agent_id is not None and recipient.receipt is not None
    workspace = (recipient.receipt.get("workspace") or {}).get("path")
    if isinstance(workspace, str) and workspace:
        rows, complete = read_waiting_rows(workspace, recipient.agent_id)
        for row in rows:
            if row.get("id") == delivery_id:
                st = (
                    "permission-pending"
                    if str(row.get("reason") or "") == "permission-pending"
                    else "held"
                )
                return st, str(row.get("id") or delivery_id), f"Already {st} in recipient store."
        if not complete:
            return "uncertain", None, "Recipient held store unreadable; keeping uncertainty debt."
    for line in sender_terminal_lines(recipient.receipt, sender_agent_id):
        if line.get("messageId") == delivery_id:
            how = str(line.get("how") or "")
            if how in _CONFIRMED_DELIVERED_HOW:
                return "accepted", None, f"Confirmed delivered via held store ({how})."
            return "pending", None, f"Prior held attempt ended without delivery ({how}); retry."
    try:
        present = host_port().seat_has_message(config, recipient.agent_id, delivery_id)
    except Exception as error:
        return "uncertain", None, f"Host proof check unavailable ({error}); keeping debt."
    return (
        ("accepted", None, "Confirmed present on recipient host seat.")
        if present
        else (None, None, "")
    )


def _execution_guard(snapshot: Mapping[str, Any]) -> SeatIdentityGuard:
    return SeatIdentityGuard.from_receipt(snapshot, check_repair_round=True, check_process=True)


def _claim_matches(live_intent: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
    return all(
        live_intent.get(k) == expected.get(k)
        for k in ("deliveryId", "recipientAgentId", "attemptStartedAt", "attemptPid")
    )


def _stamp_claimed_in_receipt(
    current: dict[str, Any],
    ledger: DeliveryLedger,
    intent_key: str,
    recipient_id: str,
    delivery_id: str,
) -> dict[str, Any] | None:
    next_ledger, stamped = ledger.with_claimed_attempt(
        intent_key,
        recipient_id=recipient_id,
        delivery_id=delivery_id,
        pid=os.getpid(),
        started_at=now_iso(),
    )
    if stamped is None:
        return None
    next_ledger.apply_to_receipt(current)
    return stamped


def _claim_intent_for_transport(
    receipt_path: Path,
    snapshot: Mapping[str, Any],
    intent_key: str,
    recipient_id: str,
    delivery_id: str,
) -> tuple[str, dict[str, Any] | None]:
    result_box: list[tuple[str, dict[str, Any] | None]] = [("skip", None)]

    def _claim(current: dict[str, Any]) -> dict[str, Any] | None:
        ledger = DeliveryLedger.from_receipt(current)
        intent = ledger.find(intent_key)
        if intent is None or intent.get("state") in NON_RETRYABLE_STATES:
            return None
        if intent.get("state") == "uncertain" and intent.get("deliveryId") == delivery_id:
            if not _in_flight_other_process(intent):
                result_box[0] = ("check_proof", intent)
            return None
        claimed = _stamp_claimed_in_receipt(current, ledger, intent_key, recipient_id, delivery_id)
        if claimed is None:
            return None
        result_box[0] = ("send", claimed)
        return current

    PipelineSeatStore.transition(
        receipt_path, _execution_guard(snapshot), _claim, touch_updated_at=False
    )
    return result_box[0]


def _mark_intent_sending_after_proof(
    receipt_path: Path,
    snapshot: Mapping[str, Any],
    claimed: Mapping[str, Any],
    recipient_id: str,
    delivery_id: str,
) -> dict[str, Any] | None:
    intent_key = str(claimed["intentKey"])
    stamped_box: list[dict[str, Any]] = []

    def _mark(current: dict[str, Any]) -> dict[str, Any] | None:
        ledger = DeliveryLedger.from_receipt(current)
        intent = ledger.find(intent_key)
        if (
            intent is None
            or intent.get("state") != "uncertain"
            or not _claim_matches(intent, claimed)
            or _in_flight_other_process(intent)
        ):
            return None
        updated = _stamp_claimed_in_receipt(current, ledger, intent_key, recipient_id, delivery_id)
        if updated is None:
            return None
        stamped_box.append(updated)
        return current

    tx = PipelineSeatStore.transition(
        receipt_path, _execution_guard(snapshot), _mark, touch_updated_at=False
    )
    return stamped_box[0] if tx.committed and stamped_box else None


def _record_intent_outcome(
    receipt_path: Path,
    snapshot: Mapping[str, Any],
    intent_key: str,
    update: IntentOutcomeUpdate,
    opts: _OutcomeCommitOpts | None = None,
) -> dict[str, Any] | None:
    commit = opts or _OutcomeCommitOpts()
    emit_box: list[dict[str, Any]] = []

    def _apply(current: dict[str, Any]) -> dict[str, Any] | None:
        ledger = DeliveryLedger.from_receipt(current)
        if commit.expected_claim is not None:
            live_intent = ledger.find(intent_key)
            if live_intent is None or not _claim_matches(live_intent, commit.expected_claim):
                return None
        ts = now_iso()
        next_ledger, prior, updated = ledger.with_outcome(
            intent_key, update, updated_at=ts, preserve_uncertain=commit.preserve_uncertain
        )
        if prior is None or updated is None:
            return None
        current["updatedAt"] = ts
        next_ledger.apply_to_receipt(current)
        if _should_emit_delivery_journal(prior, updated):
            emit_box.append(updated)
        return current

    tx = PipelineSeatStore.transition(
        receipt_path, _execution_guard(snapshot), _apply, touch_updated_at=False
    )
    if not tx.committed:
        return tx.receipt if tx.reason == "aborted" else None
    if tx.receipt is not None and emit_box:
        emit_journal_event_for_receipt(
            tx.receipt,
            "delivery_updated",
            recipientRole=str(emit_box[0].get("recipientRole") or ""),
            purpose=str(emit_box[0].get("purpose") or ""),
            deliveryState=str(emit_box[0].get("state") or update.state),
            detail=str(emit_box[0].get("detail") or update.detail),
        )
    return tx.receipt


def _dispatch_claimed_intent(
    tx: _IntentTransport,
    claimed: Mapping[str, Any],
    *,
    candidate_sender: CandidateSender | None = None,
) -> tuple[str, str, str | None]:
    try:
        if claimed.get("purpose") == PURPOSE_CANDIDATE_HANDOFF:
            return send_candidate_handoff(
                tx.config,
                tx.snapshot,
                claimed,
                recipient_agent_id=tx.recipient.agent_id,
                candidate_sender=candidate_sender,
            )
        return send_failure_notice(tx.config, tx.snapshot, claimed, tx.recipient, tx.delivery_id)
    except Exception as error:
        return "uncertain", f"Transport error: {error}", None


def _handle_unresolved_recipient(
    config: McpRuntimeConfig,
    receipt_path: Path,
    snapshot: Mapping[str, Any],
    intent: Mapping[str, Any],
    recipient: ResolvedRecipient,
) -> dict[str, Any] | None:
    purpose, role = str(intent.get("purpose") or ""), str(intent.get("recipientRole") or "")
    preserve_uncertain = False
    if (
        purpose == PURPOSE_TERMINAL_FAILURE
        and role == "reviewer"
        and recipient.state in {"missing", "unopened"}
    ):
        update = IntentOutcomeUpdate(
            state="settled", detail=recipient.detail or "No active waiting Reviewer seat."
        )
    elif (
        purpose == PURPOSE_CANDIDATE_HANDOFF
        and recipient.state == "missing"
        and is_standalone_pipeline_receipt(snapshot)
    ):
        update = IntentOutcomeUpdate(state="settled", detail="not-applicable")
    else:
        preserve_uncertain = True
        next_at, backoff = _next_retry_backoff(intent)
        mgr = (
            resolve_live_manager_recipient(config, snapshot)
            if purpose == PURPOSE_CANDIDATE_HANDOFF and recipient.state == "missing"
            else None
        )
        update = IntentOutcomeUpdate(
            state="pending",
            detail=recipient.detail or f"{role} recipient unavailable ({recipient.state}).",
            reporting_manager_id=mgr.agent_id if mgr is not None and mgr.state == "live" else None,
            next_attempt_at=next_at,
            backoff_count=backoff,
        )
    return _record_intent_outcome(
        receipt_path,
        snapshot,
        str(intent["intentKey"]),
        update,
        _OutcomeCommitOpts(preserve_uncertain=preserve_uncertain),
    )


def _outcome_update_for_result(
    state: str, detail: str, held_id: str | None, tx: _IntentTransport, intent: Mapping[str, Any]
) -> IntentOutcomeUpdate:
    next_at, backoff = (
        _next_retry_backoff(intent) if state in {"pending", "uncertain"} else (None, None)
    )
    return IntentOutcomeUpdate(
        state=state,
        detail=detail,
        recipient_id=tx.recipient.agent_id or "custom-reviewer" if state != "pending" else None,
        delivery_id=tx.delivery_id if state != "pending" else None,
        held_message_id=held_id,
        next_attempt_at=next_at,
        backoff_count=backoff,
    )


def _drain_single_intent(
    config: McpRuntimeConfig,
    receipt_path: Path,
    snapshot: Mapping[str, Any],
    intent: Mapping[str, Any],
    *,
    candidate_sender: CandidateSender | None = None,
) -> dict[str, Any] | None:
    intent_key = str(intent["intentKey"])
    custom_handoff = (
        intent.get("purpose") == PURPOSE_CANDIDATE_HANDOFF
        and candidate_sender is not None
        and candidate_sender is not deliver_candidate_to_reviewer
    )
    recipient = (
        resolve_live_manager_recipient(config, snapshot)
        if intent.get("recipientRole") == "manager"
        else resolve_live_reviewer_recipient(
            config, snapshot, allow_held_seat=(intent.get("purpose") == PURPOSE_CANDIDATE_HANDOFF)
        )
    )
    if not custom_handoff and (recipient.state != "live" or recipient.agent_id is None):
        return _handle_unresolved_recipient(config, receipt_path, snapshot, intent, recipient)
    recipient_id = recipient.agent_id or "custom-reviewer"
    delivery_id = deterministic_delivery_id(
        DeliveryIdentity(
            agent_id=first_str(snapshot.get("agentId")),
            request_id=first_str(snapshot.get("requestId")),
            repair_round=int(intent.get("repairRound") or snapshot.get("repairRound") or 1),
            purpose=first_str(intent.get("purpose")),
            recipient_role=first_str(intent.get("recipientRole")),
            recipient_id=recipient_id,
        )
    )
    with _claim_local_intent_slot(receipt_path, intent_key) as local_ok:
        if not local_ok:
            return None
        action, claimed = _claim_intent_for_transport(
            receipt_path, snapshot, intent_key, recipient_id, delivery_id
        )
        if action == "skip" or claimed is None:
            return None
        tx = _IntentTransport(config, receipt_path, snapshot, recipient, delivery_id)
        active_claim = claimed
        if action == "check_proof" and not custom_handoff:
            sender_id = (
                str(snapshot.get("agentId") or "")
                if intent.get("purpose") == PURPOSE_CANDIDATE_HANDOFF
                else "agents-remember"
            )
            pstate, held_id, pdetail = _check_uncertain_delivery_proof(
                config, recipient, delivery_id, sender_id
            )
            if pstate is not None:
                return _record_intent_outcome(
                    receipt_path,
                    snapshot,
                    intent_key,
                    _outcome_update_for_result(pstate, pdetail, held_id, tx, intent),
                    _OutcomeCommitOpts(expected_claim=claimed),
                )
            reclaimed = _mark_intent_sending_after_proof(
                receipt_path, snapshot, claimed, recipient_id, delivery_id
            )
            if reclaimed is None:
                return None
            active_claim = reclaimed
        state, detail, held_id = _dispatch_claimed_intent(
            tx, active_claim, candidate_sender=candidate_sender
        )
        return _record_intent_outcome(
            receipt_path,
            snapshot,
            intent_key,
            _outcome_update_for_result(state, detail, held_id, tx, active_claim),
            _OutcomeCommitOpts(expected_claim=active_claim),
        )


def drain_pipeline_delivery_intents(
    config: McpRuntimeConfig,
    receipt_path: Path,
    *,
    expected_receipt: Mapping[str, Any] | None = None,
    candidate_sender: CandidateSender | None = None,
    from_tick: bool = False,
) -> dict[str, Any] | None:
    """Drain actionable delivery intents for one live pipeline receipt without holding locks."""
    from agents_remember.cli.pipeline.recovery_index import (  # noqa: PLC0415
        forget_pipeline_recovery_path,
        has_unresolved_retirement_debt,
        receipt_needs_recovery,
        recovery_generation_key,
        register_pipeline_recovery_path,
    )

    snapshot = PipelineSeatStore.read_locked(receipt_path)
    if snapshot is None:
        return None
    admitted_gen = recovery_generation_key(snapshot)
    if not is_guided_pipeline_receipt(snapshot) or isinstance(snapshot.get("retiredBy"), dict):
        forget_pipeline_recovery_path(
            config.coordination_root, receipt_path, expected_generation=admitted_gen
        )
        return None
    if is_closing_receipt(snapshot):
        if not has_unresolved_retirement_debt(snapshot):
            forget_pipeline_recovery_path(
                config.coordination_root, receipt_path, expected_generation=admitted_gen
            )
        return None
    if expected_receipt is not None and not _execution_guard(expected_receipt).matches(snapshot)[0]:
        return None
    now, rround = datetime.now(UTC), int(snapshot.get("repairRound") or 1)
    actionable = [
        item
        for item in DeliveryLedger.from_receipt(snapshot).actionable(rround)
        if not from_tick or (ts := parse_iso(item.get("nextAttemptAt"))) is None or ts <= now
    ]
    latest: dict[str, Any] = snapshot
    for intent in actionable:
        updated = _drain_single_intent(
            config, receipt_path, snapshot, intent, candidate_sender=candidate_sender
        )
        if updated is not None:
            latest = updated
    if not from_tick and recovery_generation_key(latest) == admitted_gen:
        if not receipt_needs_recovery(latest):
            forget_pipeline_recovery_path(
                config.coordination_root, receipt_path, expected_generation=admitted_gen
            )
        else:
            register_pipeline_recovery_path(
                config.coordination_root,
                receipt_path,
                latest,
                expected_generation=admitted_gen,
            )
    return latest


def reconcile_authority_mismatch_receipt(
    config: McpRuntimeConfig,
    receipt_path: Path,
    *,
    expected_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Trusted supervisor reconciliation for child-reported ``authority_mismatch`` failures."""
    guard = (
        SeatIdentityGuard.from_receipt(
            expected_receipt, expected_statuses=("failed",), check_repair_round=True
        )
        if expected_receipt is not None
        else SeatIdentityGuard(expected_statuses=("failed",))
    )

    def _reconcile(current: dict[str, Any]) -> dict[str, Any] | None:
        if (
            current.get("status") != "failed"
            or current.get("stopReason") != "authority_mismatch"
            or current.get("supervisorReconcilePending") is not True
            or isinstance(current.get("retireIntent"), dict)
            or is_closing_receipt(current)
        ):
            return None
        spec = FailureIntentSpec(
            stop_reason="authority_mismatch",
            internal_reason="authority_mismatch",
            last_stage="authority",
            detail=str(current.get("detail") or "Execution authority check failed."),
        )
        attach_terminal_failure_intents(current, spec)
        current["supervisorReconcilePending"] = False
        current["updatedAt"] = now_iso()
        return current

    tx = PipelineSeatStore.transition(receipt_path, guard, _reconcile, touch_updated_at=False)
    if not tx.committed or tx.receipt is None:
        return None
    unpublish_receipt_role_agent(config, str(tx.receipt.get("agentId") or ""))
    return tx.receipt


def commit_and_notify_spawn_failure(
    config: McpRuntimeConfig,
    receipt_path: Path,
    expected_receipt: Mapping[str, Any],
    *,
    detail: str,
) -> dict[str, Any] | None:
    """Atomically settle a pre-PID spawn failure via PipelineSeatStore, unpublish, and notify."""
    from agents_remember.cli.pipeline.recovery_index import (  # noqa: PLC0415
        receipt_needs_recovery,
        register_pipeline_recovery_path,
    )

    guard = SeatIdentityGuard.from_receipt(
        expected_receipt,
        expected_statuses=("starting",),
        check_repair_round=True,
        require_no_process=True,
    )

    def _fail(current: dict[str, Any]) -> dict[str, Any]:
        now = now_iso()
        outcome = {
            "status": "failed",
            "stopReason": "spawn_failed",
            "detail": detail,
            "computationOk": False,
            "evidenceFlushed": False,
            "innerSeatsArchived": True,
            "handoffDelivered": False,
            "pendingDelivery": None,
        }
        current.update(
            status="failed",
            stopReason="spawn_failed",
            detail=detail,
            updatedAt=now,
            terminalObservedAt=now,
            pipelineOutcome=outcome,
        )
        spec = FailureIntentSpec("spawn_failed", "spawn_failed", "spawn", detail)
        attach_terminal_failure_intents(current, spec)
        return current

    tx = PipelineSeatStore.transition(receipt_path, guard, _fail, touch_updated_at=False)
    if not tx.committed or tx.receipt is None:
        return None
    committed = tx.receipt
    unpublish_receipt_role_agent(config, str(committed.get("agentId") or ""))
    if receipt_needs_recovery(committed):
        register_pipeline_recovery_path(config.coordination_root, receipt_path, committed)
    with contextlib.suppress(Exception):
        return drain_pipeline_delivery_intents(config, receipt_path, expected_receipt=committed)
    return committed


__all__ = [
    "IN_FLIGHT_UNCERTAIN_SECONDS",
    "PIPELINE_RETRY_BACKOFF_SECONDS",
    "commit_and_notify_spawn_failure",
    "drain_pipeline_delivery_intents",
    "reconcile_authority_mismatch_receipt",
]
