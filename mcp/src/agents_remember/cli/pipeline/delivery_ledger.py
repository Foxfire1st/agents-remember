"""Pure delivery intent ledger, deterministic delivery IDs, and receipt delivery predicates.

Stateless receipt-dict transforms for durable per-recipient delivery intents and top-level
``pipelineOutcome`` / ``pendingDelivery`` summary projection. Performs zero file I/O.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from agents_remember.cli.pipeline.seat_store import (
    PipelineReceiptError,
    nonblank_str,
    now_iso,
)

PURPOSE_TERMINAL_FAILURE: Final = "terminal_failure"
PURPOSE_CANDIDATE_HANDOFF: Final = "candidate_handoff"

DELIVERY_STATES: Final[frozenset[str]] = frozenset(
    {
        "pending",
        "accepted",
        "held",
        "permission-pending",
        "refused",
        "uncertain",
        "settled",
        "superseded",
    }
)
NON_RETRYABLE_STATES: Final[frozenset[str]] = frozenset(
    {"accepted", "held", "permission-pending", "settled", "superseded"}
)

_DELIVERY_NAMESPACE: Final = uuid.UUID("a3f5c812-7e41-4b90-8c3e-6d12f49b0a17")
_INTAKE_REVIEWER_CHECKED: Final = "reviewer-checked"
_INTAKE_STANDALONE_DASHBOARD: Final = "standalone-dashboard"


@dataclass(frozen=True, slots=True)
class DeliveryIdentity:
    """Stable key tuple for one per-recipient pipeline delivery intent."""

    agent_id: str
    request_id: str
    repair_round: int
    purpose: str
    recipient_role: str
    recipient_id: str


@dataclass(frozen=True, slots=True)
class FailureIntentSpec:
    """Terminal failure facts persisted into durable per-recipient intents."""

    stop_reason: str
    internal_reason: str = ""
    last_stage: str = ""
    detail: str = ""
    report_path: str = ""
    review_round: int | None = None
    surviving_work: str = ""


@dataclass(frozen=True, slots=True)
class IntentOutcomeUpdate:
    """Recorded transport/resolution outcome for one delivery intent."""

    state: str
    detail: str
    recipient_id: str | None = None
    delivery_id: str | None = None
    held_message_id: str | None = None
    reporting_manager_id: str | None = None
    next_attempt_at: str | None = None
    backoff_count: int | None = None


def _intent_key(request_id: str, repair_round: int, purpose: str, recipient_role: str) -> str:
    return f"{request_id}:{repair_round}:{purpose}:{recipient_role}"


def _supersede_prior_rounds(
    intents: tuple[dict[str, Any], ...], repair_round: int, ts: str
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for raw in intents:
        item = dict(raw)
        if int(item.get("repairRound") or 0) != repair_round and item.get("state") in {
            "pending",
            "uncertain",
        }:
            item.update(
                state="superseded", detail=f"Superseded by round {repair_round}.", updatedAt=ts
            )
            item.pop("nextAttemptAt", None)
        result.append(item)
    return result


def _apply_backoff_and_refs(updated: dict[str, Any], update: IntentOutcomeUpdate) -> None:
    if update.held_message_id is not None:
        updated["heldMessageId"] = update.held_message_id
    if update.reporting_manager_id is not None:
        updated["reportingManagerAgentId"] = update.reporting_manager_id
    eff_state = str(updated.get("state") or "")
    if eff_state in {"pending", "uncertain"} and update.next_attempt_at is not None:
        updated["nextAttemptAt"] = update.next_attempt_at
        if update.backoff_count is not None:
            updated["backoffCount"] = update.backoff_count
    elif eff_state not in {"pending", "uncertain"}:
        updated.pop("nextAttemptAt", None)


def _merge_outcome(
    prior: Mapping[str, Any],
    update: IntentOutcomeUpdate,
    *,
    updated_at: str,
    preserve_uncertain: bool,
) -> dict[str, Any]:
    updated = dict(prior)
    keep_uncertain = (
        preserve_uncertain
        and prior.get("state") == "uncertain"
        and bool(nonblank_str(prior.get("deliveryId")))
        and update.state == "pending"
    )
    if keep_uncertain:
        updated["state"] = "uncertain"
        updated["detail"] = update.detail
    else:
        if update.state not in DELIVERY_STATES:
            raise PipelineReceiptError(f"Invalid delivery intent state: {update.state!r}")
        updated["state"] = update.state
        updated["detail"] = update.detail
        if update.recipient_id is not None:
            updated["recipientAgentId"] = update.recipient_id
        elif update.state == "pending":
            updated["recipientAgentId"] = None
            updated["deliveryId"] = None
        if update.delivery_id is not None:
            updated["deliveryId"] = update.delivery_id
    _apply_backoff_and_refs(updated, update)
    updated["updatedAt"] = updated_at
    return updated


@dataclass(frozen=True, slots=True)
class DeliveryLedger:
    """Immutable typed ledger owning ``pipelineDeliveries`` mutations and summary projection."""

    intents: tuple[dict[str, Any], ...] = ()

    @classmethod
    def from_receipt(cls, receipt: Mapping[str, Any]) -> DeliveryLedger:
        raw = receipt.get("pipelineDeliveries")
        if not isinstance(raw, list):
            return cls()
        return cls(intents=tuple(dict(item) for item in raw if isinstance(item, dict)))

    def apply_to_receipt(self, receipt: dict[str, Any]) -> None:
        receipt["pipelineDeliveries"] = [dict(item) for item in self.intents]
        sync_receipt_delivery_summary(receipt)

    def find(self, intent_key: str) -> dict[str, Any] | None:
        for item in self.intents:
            if item.get("intentKey") == intent_key:
                return dict(item)
        return None

    def actionable(self, repair_round: int) -> tuple[dict[str, Any], ...]:
        return tuple(
            dict(item)
            for item in self.intents
            if int(item.get("repairRound") or 1) == repair_round
            and item.get("state") in {"pending", "uncertain"}
        )

    def with_claimed_attempt(
        self,
        intent_key: str,
        *,
        recipient_id: str,
        delivery_id: str,
        pid: int,
        started_at: str | None = None,
    ) -> tuple[DeliveryLedger, dict[str, Any] | None]:
        ts = started_at or now_iso()
        updated_items: list[dict[str, Any]] = []
        claimed: dict[str, Any] | None = None
        for item in self.intents:
            if item.get("intentKey") != intent_key:
                updated_items.append(dict(item))
                continue
            if item.get("state") in NON_RETRYABLE_STATES:
                return self, None
            stamped = {
                **item,
                "recipientAgentId": recipient_id,
                "deliveryId": delivery_id,
                "state": "uncertain",
                "attemptStartedAt": ts,
                "attemptPid": pid,
                "attempts": int(item.get("attempts") or 0) + 1,
                "updatedAt": ts,
            }
            claimed = dict(stamped)
            updated_items.append(stamped)
        if claimed is None:
            return self, None
        return DeliveryLedger(tuple(updated_items)), claimed

    def with_outcome(
        self,
        intent_key: str,
        update: IntentOutcomeUpdate,
        *,
        updated_at: str | None = None,
        preserve_uncertain: bool = False,
    ) -> tuple[DeliveryLedger, dict[str, Any] | None, dict[str, Any] | None]:
        ts = updated_at or now_iso()
        updated_items: list[dict[str, Any]] = []
        prior_copy: dict[str, Any] | None = None
        updated_copy: dict[str, Any] | None = None
        for item in self.intents:
            if item.get("intentKey") != intent_key:
                updated_items.append(dict(item))
                continue
            if item.get("state") in NON_RETRYABLE_STATES:
                return self, None, None
            prior_copy = dict(item)
            merged = _merge_outcome(
                item, update, updated_at=ts, preserve_uncertain=preserve_uncertain
            )
            updated_copy = dict(merged)
            updated_items.append(merged)
        if updated_copy is None:
            return self, None, None
        return DeliveryLedger(tuple(updated_items)), prior_copy, updated_copy

    def with_superseded_for_replacement(self, *, updated_at: str | None = None) -> DeliveryLedger:
        ts = updated_at or now_iso()
        updated_items: list[dict[str, Any]] = []
        for raw in self.intents:
            item = dict(raw)
            if item.get("state") in {"pending", "uncertain"}:
                item.update(
                    state="superseded", detail="Superseded by replacement leaf seat.", updatedAt=ts
                )
                item.pop("nextAttemptAt", None)
            updated_items.append(item)
        return DeliveryLedger(tuple(updated_items))

    def with_terminal_failure(
        self,
        receipt: Mapping[str, Any],
        spec: FailureIntentSpec,
        *,
        roles: tuple[str, ...],
        updated_at: str | None = None,
    ) -> DeliveryLedger:
        ts = updated_at or now_iso()
        request_id = str(receipt.get("requestId") or "")
        repair_round = int(receipt.get("repairRound") or 1)
        default_report_path = receipt_report_path(receipt)
        deliveries = _supersede_prior_rounds(self.intents, repair_round, ts)
        existing_keys = {str(d.get("intentKey") or "") for d in deliveries}
        for role in roles:
            key = _intent_key(request_id, repair_round, PURPOSE_TERMINAL_FAILURE, role)
            if key not in existing_keys:
                entry: dict[str, Any] = {
                    "intentKey": key,
                    "purpose": PURPOSE_TERMINAL_FAILURE,
                    "repairRound": repair_round,
                    "recipientRole": role,
                    "recipientAgentId": None,
                    "deliveryId": None,
                    "state": "pending",
                    "stopReason": spec.stop_reason,
                    "internalReason": spec.internal_reason or spec.stop_reason,
                    "lastStage": spec.last_stage,
                    "detail": spec.detail,
                    "reportPath": spec.report_path or default_report_path,
                    "attempts": 0,
                    "updatedAt": ts,
                }
                if spec.review_round is not None:
                    entry["reviewRound"] = spec.review_round
                if spec.surviving_work:
                    entry["survivingWork"] = spec.surviving_work
                deliveries.append(entry)
        return DeliveryLedger(tuple(deliveries))

    def with_candidate_handoff(
        self,
        receipt: Mapping[str, Any],
        *,
        code_tree: str,
        memory_tree: str,
        report_path: str,
        updated_at: str | None = None,
    ) -> DeliveryLedger:
        ts = updated_at or now_iso()
        request_id = str(receipt.get("requestId") or "")
        repair_round = int(receipt.get("repairRound") or 1)
        deliveries = _supersede_prior_rounds(self.intents, repair_round, ts)
        key = _intent_key(request_id, repair_round, PURPOSE_CANDIDATE_HANDOFF, "reviewer")
        if not any(d.get("intentKey") == key for d in deliveries):
            deliveries.append(
                {
                    "intentKey": key,
                    "purpose": PURPOSE_CANDIDATE_HANDOFF,
                    "repairRound": repair_round,
                    "recipientRole": "reviewer",
                    "recipientAgentId": None,
                    "deliveryId": None,
                    "state": "pending",
                    "codeTree": code_tree,
                    "memoryTree": memory_tree,
                    "reportPath": report_path,
                    "detail": "Pending candidate handoff to leaf Reviewer.",
                    "attempts": 0,
                    "updatedAt": ts,
                }
            )
        return DeliveryLedger(tuple(deliveries))


def has_master_enclosure(receipt: Mapping[str, Any]) -> bool:
    """True when the receipt belongs to a managed master/task selection rather than standalone."""
    selection = receipt.get("selection")
    master_ref = selection.get("masterDocumentRef") if isinstance(selection, Mapping) else None
    return (
        isinstance(master_ref, Mapping)
        and bool(nonblank_str(master_ref.get("repository")))
        and bool(nonblank_str(master_ref.get("path")))
    )


def is_standalone_pipeline_receipt(receipt: Mapping[str, Any]) -> bool:
    """True when the receipt is a standalone Dashboard launch or lacks a master selection."""
    return receipt.get("intakeMode") == _INTAKE_STANDALONE_DASHBOARD or not has_master_enclosure(
        receipt
    )


def reviewer_is_waiting_on_curator(receipt: Mapping[str, Any]) -> bool:
    """True when Reviewer handed work to this Curator (checked intake or repairRound >= 2)."""
    if receipt.get("intakeMode") == _INTAKE_STANDALONE_DASHBOARD:
        return False
    return (
        receipt.get("intakeMode") == _INTAKE_REVIEWER_CHECKED
        or int(receipt.get("repairRound") or 1) >= 2
    )


def receipt_report_path(receipt: Mapping[str, Any]) -> str:
    report = receipt.get("report")
    if isinstance(report, Mapping):
        for key in ("canonicalPath", "path"):
            if isinstance(report.get(key), str) and report[key]:
                return report[key]
    spec = receipt.get("pipelineLaunchSpec")
    if isinstance(spec, Mapping) and isinstance(spec.get("reportPath"), str):
        return spec["reportPath"]
    return ""


def deterministic_delivery_id(identity: DeliveryIdentity) -> str:
    """Stable UUIDv5 delivery ID bound before transport across retries and recovery polls."""
    raw = (
        f"{identity.agent_id}|{identity.request_id}|{identity.repair_round}|"
        f"{identity.purpose}|{identity.recipient_role}|{identity.recipient_id}"
    )
    return str(uuid.uuid5(_DELIVERY_NAMESPACE, raw))


def suppress_pending_deliveries_for_replacement(receipt: dict[str, Any]) -> None:
    """Suppress unsent intents on replacement while preserving all settled/sent evidence."""
    ledger = DeliveryLedger.from_receipt(receipt).with_superseded_for_replacement()
    if "pipelineDeliveries" in receipt or ledger.intents:
        receipt["pipelineDeliveries"] = [dict(item) for item in ledger.intents]
    outcome = receipt.get("pipelineOutcome")
    if isinstance(outcome, dict):
        updated = {**outcome, "pendingDelivery": None}
        if updated.get("deliveryState") in {"pending", "uncertain", "refused"}:
            updated["deliveryState"] = "superseded"
        receipt["pipelineOutcome"] = updated
    receipt.pop("pendingDelivery", None)


def attach_terminal_failure_intents(receipt: dict[str, Any], spec: FailureIntentSpec) -> bool:
    """Attach pending failure notification intents atomically via ``DeliveryLedger``."""
    roles = tuple(
        [
            *(["manager"] if not is_standalone_pipeline_receipt(receipt) else []),
            *(["reviewer"] if reviewer_is_waiting_on_curator(receipt) else []),
        ]
    )
    ledger = DeliveryLedger.from_receipt(receipt).with_terminal_failure(receipt, spec, roles=roles)
    receipt["pipelineDeliveries"] = [dict(item) for item in ledger.intents]
    if not roles:
        _set_delivery_summary(receipt, delivery_state="not-applicable", pending_delivery=None)
        return False
    sync_receipt_delivery_summary(receipt)
    return True


def attach_candidate_handoff_intent(
    receipt: dict[str, Any], *, code_tree: str, memory_tree: str, report_path: str
) -> bool:
    """Commit a pending candidate-handoff intent atomically via ``DeliveryLedger``."""
    DeliveryLedger.from_receipt(receipt).with_candidate_handoff(
        receipt, code_tree=code_tree, memory_tree=memory_tree, report_path=report_path
    ).apply_to_receipt(receipt)
    return True


def _set_delivery_summary(
    receipt: dict[str, Any],
    *,
    delivery_state: str,
    pending_delivery: dict[str, Any] | None,
    handoff_delivered: bool | None = None,
    held_message_id: str | None = None,
) -> None:
    outcome = {
        **dict(receipt.get("pipelineOutcome") or {}),
        "deliveryState": delivery_state,
        "pendingDelivery": pending_delivery,
    }
    if handoff_delivered is not None:
        outcome["handoffDelivered"] = handoff_delivered
    if held_message_id is not None:
        outcome["heldMessageId"] = held_message_id
    receipt["pipelineOutcome"] = outcome
    if pending_delivery is not None:
        receipt["pendingDelivery"] = pending_delivery
    else:
        receipt.pop("pendingDelivery", None)


def _apply_failure_intent_summary(
    receipt: dict[str, Any], current_intents: list[dict[str, Any]]
) -> None:
    unresolved = [
        d for d in current_intents if d.get("state") in {"pending", "uncertain", "refused"}
    ]
    if unresolved:
        first = unresolved[0]
        state = str(first.get("state") or "pending")
        _set_delivery_summary(
            receipt,
            delivery_state=state,
            pending_delivery={
                "state": state,
                "purpose": PURPOSE_TERMINAL_FAILURE,
                "recipientRole": first.get("recipientRole"),
                "recipientAgentId": first.get("recipientAgentId"),
                "deliveryId": first.get("deliveryId"),
                "reason": str(first.get("detail") or "Terminal failure notification pending."),
                "pendingCount": len(unresolved),
            },
        )
        return
    held_like = [d for d in current_intents if d.get("state") in {"held", "permission-pending"}]
    if held_like:
        first = held_like[0]
        state = str(first.get("state") or "held")
        held_id = first.get("heldMessageId")
        _set_delivery_summary(
            receipt,
            delivery_state=state,
            pending_delivery={
                "state": state,
                "purpose": PURPOSE_TERMINAL_FAILURE,
                "recipientRole": first.get("recipientRole"),
                "recipientAgentId": first.get("recipientAgentId"),
                "heldMessageId": held_id,
                "deliveryId": first.get("deliveryId"),
                "reason": str(first.get("detail") or f"Failure notice {state}."),
            },
            held_message_id=held_id if isinstance(held_id, str) else None,
        )
        return
    _set_delivery_summary(receipt, delivery_state="delivered", pending_delivery=None)


def _apply_handoff_summary(receipt: dict[str, Any], handoff: Mapping[str, Any]) -> None:
    state = str(handoff.get("state") or "pending")
    if state == "accepted":
        _set_delivery_summary(
            receipt, delivery_state="delivered", pending_delivery=None, handoff_delivered=True
        )
        return
    if state == "settled" and handoff.get("detail") == "not-applicable":
        _set_delivery_summary(
            receipt, delivery_state="not-applicable", pending_delivery=None, handoff_delivered=False
        )
        return
    base = {
        "recipientRole": "reviewer",
        "codeTree": handoff.get("codeTree"),
        "memoryTree": handoff.get("memoryTree"),
        "reportPath": handoff.get("reportPath"),
    }
    if state in {"held", "permission-pending"}:
        public_state = "queued" if state == "held" else "permission-pending"
        held_id = handoff.get("heldMessageId")
        _set_delivery_summary(
            receipt,
            delivery_state=public_state,
            pending_delivery={
                **base,
                "state": public_state,
                "recipientAgentId": handoff.get("recipientAgentId"),
                "heldMessageId": held_id,
                "deliveryId": handoff.get("deliveryId"),
                "reason": str(
                    handoff.get("detail")
                    or "Reviewer seat held the candidate message for delivery when ready."
                ),
            },
            handoff_delivered=False,
            held_message_id=held_id if isinstance(held_id, str) else None,
        )
        return
    pending: dict[str, Any] = {
        **base,
        "state": state,
        "reason": str(handoff.get("detail") or "Candidate handoff pending."),
        **{
            k: handoff[k]
            for k in ("recipientAgentId", "deliveryId", "reportingManagerAgentId")
            if handoff.get(k)
        },
    }
    _set_delivery_summary(
        receipt, delivery_state=state, pending_delivery=pending, handoff_delivered=False
    )


def sync_receipt_delivery_summary(receipt: dict[str, Any]) -> None:
    """Derive top-level receipt deliveryState and pendingDelivery from current-round intents."""
    repair_round = int(receipt.get("repairRound") or 1)
    current_intents = [
        d
        for d in (receipt.get("pipelineDeliveries") or ())
        if isinstance(d, dict) and int(d.get("repairRound") or 1) == repair_round
    ]
    if not current_intents:
        _set_delivery_summary(receipt, delivery_state="not-applicable", pending_delivery=None)
        return
    handoff = next(
        (d for d in current_intents if d.get("purpose") == PURPOSE_CANDIDATE_HANDOFF), None
    )
    if handoff is not None:
        _apply_handoff_summary(receipt, handoff)
    else:
        _apply_failure_intent_summary(receipt, current_intents)
