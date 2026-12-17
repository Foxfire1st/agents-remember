"""Receipt validation, live recipient resolution, and durable intent state for pipeline seats.

Owns strict ``(requestId, agentId, heldStoreGeneration, repairRound, pipelineProcess)``
matching, exact master-selection Manager resolution (without ``parentAgentId`` fallback),
active waiting-Reviewer lookup, and atomic per-recipient intent state persistence.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.role_launcher import RoleSelection

PURPOSE_TERMINAL_FAILURE = "terminal_failure"
PURPOSE_CANDIDATE_HANDOFF = "candidate_handoff"

DELIVERY_STATES = frozenset(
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
NON_RETRYABLE_STATES = frozenset(
    {"accepted", "held", "permission-pending", "settled", "superseded"}
)

_DELIVERY_NAMESPACE = uuid.UUID("a3f5c812-7e41-4b90-8c3e-6d12f49b0a17")
_INTAKE_REVIEWER_CHECKED = "reviewer-checked"
_INTAKE_STANDALONE_DASHBOARD = "standalone-dashboard"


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


@dataclass(frozen=True, slots=True)
class ResolvedRecipient:
    """Live recipient lookup outcome (distinct from unreadable/missing/unopened states)."""

    state: str  # "live" | "missing" | "unreadable" | "unopened"
    agent_id: str | None = None
    receipt_path: Path | None = None
    receipt: dict[str, Any] | None = None
    detail: str = ""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def is_closing_receipt(receipt: Mapping[str, Any]) -> bool:
    archive = receipt.get("leafArchive")
    return isinstance(archive, Mapping) and archive.get("closing") is True


def deterministic_delivery_id(identity: DeliveryIdentity) -> str:
    """Stable UUIDv5 delivery ID bound before transport across retries and recovery polls."""
    raw = (
        f"{identity.agent_id}|{identity.request_id}|{identity.repair_round}|"
        f"{identity.purpose}|{identity.recipient_role}|{identity.recipient_id}"
    )
    return str(uuid.uuid5(_DELIVERY_NAMESPACE, raw))


def _same_process_identity(current: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
    cur_proc = current.get("pipelineProcess")
    exp_proc = expected.get("pipelineProcess")
    if exp_proc is None:
        return cur_proc is None
    if not isinstance(exp_proc, Mapping) or not isinstance(cur_proc, Mapping):
        return False
    return (
        cur_proc.get("pid") == exp_proc.get("pid")
        and cur_proc.get("startTicks") == exp_proc.get("startTicks")
        and cur_proc.get("bootId") == exp_proc.get("bootId")
    )


def same_live_pipeline_execution(
    current: Mapping[str, Any],
    expected: Mapping[str, Any],
    *,
    require_starting: bool = False,
) -> bool:
    """Validate exact generation, round, process identity, and open occupancy under lock."""
    if (
        current.get("requestId") != expected.get("requestId")
        or current.get("agentId") != expected.get("agentId")
        or current.get("heldStoreGeneration") != expected.get("heldStoreGeneration")
        or int(current.get("repairRound") or 1) != int(expected.get("repairRound") or 1)
        or is_closing_receipt(current)
        or isinstance(current.get("retiredBy"), dict)
        or isinstance(current.get("retireIntent"), dict)
    ):
        return False
    if require_starting:
        return current.get("status") == "starting" and current.get("pipelineProcess") is None
    return _same_process_identity(current, expected)


def has_master_enclosure(receipt: Mapping[str, Any]) -> bool:
    """True when the receipt belongs to a managed master/task selection rather than standalone."""
    selection = receipt.get("selection")
    if not isinstance(selection, Mapping):
        return False
    master_ref = selection.get("masterDocumentRef")
    return (
        isinstance(master_ref, Mapping)
        and isinstance(master_ref.get("repository"), str)
        and bool(master_ref.get("repository"))
        and isinstance(master_ref.get("path"), str)
        and bool(master_ref.get("path"))
    )


def is_standalone_pipeline_receipt(receipt: Mapping[str, Any]) -> bool:
    """True when the receipt is a standalone Dashboard launch or lacks a master selection.

    Parentless Dashboard Curator launches still carry ``selection.masterDocumentRef``
    (required by ``PARENTLESS_START_SELECTIONS``), so ``intakeMode == 'standalone-dashboard'``
    explicitly discriminates standalone runs from managed runs.
    """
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


def _holder_agent_id(receipt: Mapping[str, Any]) -> str | None:
    execution = receipt.get("execution")
    if isinstance(execution, Mapping):
        exec_id = execution.get("agentId")
        if isinstance(exec_id, str) and exec_id:
            return exec_id
    agent_id = receipt.get("agentId")
    return agent_id if isinstance(agent_id, str) and agent_id else None


def _read_seat_receipt_for_selection(
    config: McpRuntimeConfig, selection_payload: Mapping[str, Any], label: str
) -> tuple[Path | None, dict[str, Any] | None, ResolvedRecipient | None]:
    from agents_remember.cli.role_launch_receipts import _receipt_path  # noqa: PLC0415

    try:
        seat_path = _receipt_path(config, RoleSelection.model_validate(dict(selection_payload)))
    except Exception as error:
        return (
            None,
            None,
            ResolvedRecipient(state="unreadable", detail=f"{label} selection unreadable: {error}"),
        )
    if not seat_path.is_file():
        return (
            seat_path,
            None,
            ResolvedRecipient(state="missing", detail=f"No live {label} receipt exists."),
        )
    try:
        loaded = json.loads(seat_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return (
            seat_path,
            None,
            ResolvedRecipient(
                state="unreadable",
                detail=f"{label} receipt at {seat_path.as_posix()} is unreadable: {error}",
            ),
        )
    if (
        not isinstance(loaded, dict)
        or isinstance(loaded.get("retiredBy"), dict)
        or is_closing_receipt(loaded)
        or str(loaded.get("status") or "") == "rejected"
    ):
        return (
            seat_path,
            None,
            ResolvedRecipient(state="missing", detail=f"{label} seat is retired or closed."),
        )
    return seat_path, loaded, None


def resolve_live_manager_recipient(
    config: McpRuntimeConfig, receipt: Mapping[str, Any]
) -> ResolvedRecipient:
    """Resolve current live Manager strictly from exact master selection (no parentAgentId fallback)."""
    selection = receipt.get("selection")
    if not isinstance(selection, Mapping) or not has_master_enclosure(receipt):
        return ResolvedRecipient(state="missing", detail="Receipt has no master selection.")
    mgr_path, mgr_receipt, err = _read_seat_receipt_for_selection(
        config,
        {
            "role": "manager",
            "sprintDocumentRef": selection.get("sprintDocumentRef"),
            "masterDocumentRef": dict(selection["masterDocumentRef"]),
        },
        "Master Manager",
    )
    if err is not None or mgr_path is None or mgr_receipt is None:
        return err or ResolvedRecipient(state="missing", detail="No live Master Manager receipt.")
    agent_id = _holder_agent_id(mgr_receipt)
    if agent_id is None:
        return ResolvedRecipient(
            state="unreadable", detail="Master Manager receipt has no resolvable agentId."
        )
    return ResolvedRecipient(
        state="live", agent_id=agent_id, receipt_path=mgr_path, receipt=mgr_receipt
    )


def resolve_live_reviewer_recipient(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    *,
    allow_held_seat: bool,
) -> ResolvedRecipient:
    """Resolve the leaf's live Reviewer; never open an unrelated held Reviewer for failures."""
    selection = receipt.get("selection")
    if not isinstance(selection, Mapping):
        return ResolvedRecipient(state="missing", detail="Receipt has no leaf selection.")
    rev_path, rev_receipt, err = _read_seat_receipt_for_selection(
        config,
        {
            "role": "reviewer",
            "sprintDocumentRef": selection.get("sprintDocumentRef"),
            "masterDocumentRef": selection.get("masterDocumentRef"),
            "taskDocumentRef": selection.get("taskDocumentRef"),
        },
        "Leaf Reviewer",
    )
    if err is not None or rev_path is None or rev_receipt is None:
        return err or ResolvedRecipient(state="missing", detail="No live Leaf Reviewer receipt.")
    if not allow_held_seat and (
        rev_receipt.get("status") == "held" or rev_receipt.get("hostAgentExists") is False
    ):
        return ResolvedRecipient(
            state="unopened",
            detail="Leaf Reviewer seat is reserved/unopened; leaving it closed.",
        )
    agent_id = _holder_agent_id(rev_receipt)
    if agent_id is None:
        return ResolvedRecipient(
            state="unreadable", detail="Leaf Reviewer receipt has no resolvable agentId."
        )
    return ResolvedRecipient(
        state="live", agent_id=agent_id, receipt_path=rev_path, receipt=rev_receipt
    )


def receipt_report_path(receipt: Mapping[str, Any]) -> str:
    report = receipt.get("report")
    if isinstance(report, Mapping):
        for key in ("canonicalPath", "path"):
            val = report.get(key)
            if isinstance(val, str) and val:
                return val
    spec = receipt.get("pipelineLaunchSpec")
    if isinstance(spec, Mapping) and isinstance(spec.get("reportPath"), str):
        return spec["reportPath"]
    return ""


def _intent_key(request_id: str, repair_round: int, purpose: str, recipient_role: str) -> str:
    return f"{request_id}:{repair_round}:{purpose}:{recipient_role}"


def _supersede_prior_round_intents(deliveries: list[dict[str, Any]], repair_round: int) -> None:
    now = _now_iso()
    for item in deliveries:
        if int(item.get("repairRound") or 0) != repair_round and item.get("state") in {
            "pending",
            "uncertain",
        }:
            item["state"] = "superseded"
            item["detail"] = f"Superseded by round {repair_round}."
            item["updatedAt"] = now


def suppress_pending_deliveries_for_replacement(receipt: dict[str, Any]) -> None:
    """Suppress unsent intents on replacement while preserving all settled/sent evidence."""
    raw = receipt.get("pipelineDeliveries")
    if isinstance(raw, list):
        now = _now_iso()
        for item in raw:
            if isinstance(item, dict) and item.get("state") in {"pending", "uncertain"}:
                item["state"] = "superseded"
                item["detail"] = "Superseded by replacement leaf seat."
                item["updatedAt"] = now
                item.pop("nextAttemptAt", None)
    outcome = receipt.get("pipelineOutcome")
    if isinstance(outcome, dict):
        updated = dict(outcome)
        updated["pendingDelivery"] = None
        if updated.get("deliveryState") in {"pending", "uncertain", "refused"}:
            updated["deliveryState"] = "superseded"
        receipt["pipelineOutcome"] = updated
    receipt.pop("pendingDelivery", None)


def attach_terminal_failure_intents(receipt: dict[str, Any], spec: FailureIntentSpec) -> bool:
    """Attach pending failure notification intents atomically under the receipt lock."""
    repair_round = int(receipt.get("repairRound") or 1)
    request_id = str(receipt.get("requestId") or "")
    deliveries = [d for d in (receipt.get("pipelineDeliveries") or ()) if isinstance(d, dict)]
    _supersede_prior_round_intents(deliveries, repair_round)
    roles: list[str] = []
    if not is_standalone_pipeline_receipt(receipt):
        roles.append("manager")
    if reviewer_is_waiting_on_curator(receipt):
        roles.append("reviewer")
    now = _now_iso()
    existing_keys = {str(d.get("intentKey") or "") for d in deliveries}
    for role in roles:
        key = _intent_key(request_id, repair_round, PURPOSE_TERMINAL_FAILURE, role)
        if key in existing_keys:
            continue
        deliveries.append(
            {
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
                "reportPath": spec.report_path or receipt_report_path(receipt),
                "attempts": 0,
                "updatedAt": now,
            }
        )
    receipt["pipelineDeliveries"] = deliveries
    if not roles:
        _set_delivery_summary(receipt, delivery_state="not-applicable", pending_delivery=None)
        return False
    sync_receipt_delivery_summary(receipt)
    return True


def attach_candidate_handoff_intent(
    receipt: dict[str, Any],
    *,
    code_tree: str,
    memory_tree: str,
    report_path: str,
) -> bool:
    """Commit a pending candidate-handoff intent atomically BEFORE sending on a managed round."""
    repair_round = int(receipt.get("repairRound") or 1)
    request_id = str(receipt.get("requestId") or "")
    deliveries = [d for d in (receipt.get("pipelineDeliveries") or ()) if isinstance(d, dict)]
    _supersede_prior_round_intents(deliveries, repair_round)
    now = _now_iso()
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
                "updatedAt": now,
            }
        )
    receipt["pipelineDeliveries"] = deliveries
    sync_receipt_delivery_summary(receipt)
    return True


def _set_delivery_summary(
    receipt: dict[str, Any],
    *,
    delivery_state: str,
    pending_delivery: dict[str, Any] | None,
    handoff_delivered: bool | None = None,
    held_message_id: str | None = None,
) -> None:
    outcome = dict(receipt.get("pipelineOutcome") or {})
    outcome["deliveryState"] = delivery_state
    outcome["pendingDelivery"] = pending_delivery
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
        _set_delivery_summary(
            receipt,
            delivery_state=state,
            pending_delivery={
                "state": state,
                "purpose": PURPOSE_TERMINAL_FAILURE,
                "recipientRole": first.get("recipientRole"),
                "recipientAgentId": first.get("recipientAgentId"),
                "heldMessageId": first.get("heldMessageId"),
                "deliveryId": first.get("deliveryId"),
                "reason": str(first.get("detail") or f"Failure notice {state}."),
            },
            held_message_id=first.get("heldMessageId"),
        )
        return
    _set_delivery_summary(receipt, delivery_state="delivered", pending_delivery=None)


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
        return
    _apply_failure_intent_summary(receipt, current_intents)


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
    if state in {"held", "permission-pending"}:
        public_state = "queued" if state == "held" else "permission-pending"
        held_id = handoff.get("heldMessageId")
        _set_delivery_summary(
            receipt,
            delivery_state=public_state,
            pending_delivery={
                "state": public_state,
                "recipientRole": "reviewer",
                "recipientAgentId": handoff.get("recipientAgentId"),
                "heldMessageId": held_id,
                "deliveryId": handoff.get("deliveryId"),
                "reason": str(
                    handoff.get("detail")
                    or "Reviewer seat held the candidate message for delivery when ready."
                ),
                "codeTree": handoff.get("codeTree"),
                "memoryTree": handoff.get("memoryTree"),
                "reportPath": handoff.get("reportPath"),
            },
            handoff_delivered=False,
            held_message_id=str(held_id) if isinstance(held_id, str) else None,
        )
        return
    pending: dict[str, Any] = {
        "state": state,
        "recipientRole": "reviewer",
        "reason": str(handoff.get("detail") or "Candidate handoff pending."),
        "codeTree": handoff.get("codeTree"),
        "memoryTree": handoff.get("memoryTree"),
        "reportPath": handoff.get("reportPath"),
    }
    for key in ("recipientAgentId", "deliveryId", "reportingManagerAgentId"):
        if handoff.get(key):
            pending[key] = handoff[key]
    _set_delivery_summary(
        receipt, delivery_state=state, pending_delivery=pending, handoff_delivered=False
    )


__all__ = [
    "DELIVERY_STATES",
    "NON_RETRYABLE_STATES",
    "PURPOSE_CANDIDATE_HANDOFF",
    "PURPOSE_TERMINAL_FAILURE",
    "DeliveryIdentity",
    "FailureIntentSpec",
    "IntentOutcomeUpdate",
    "ResolvedRecipient",
    "attach_candidate_handoff_intent",
    "attach_terminal_failure_intents",
    "deterministic_delivery_id",
    "has_master_enclosure",
    "is_closing_receipt",
    "is_standalone_pipeline_receipt",
    "receipt_report_path",
    "resolve_live_manager_recipient",
    "resolve_live_reviewer_recipient",
    "reviewer_is_waiting_on_curator",
    "same_live_pipeline_execution",
    "suppress_pending_deliveries_for_replacement",
    "sync_receipt_delivery_summary",
]
