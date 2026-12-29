"""Live Manager/Reviewer recipient lookup and outbound pipeline message transport.

Resolves current live Manager and Reviewer seats strictly from canonical task selections
(never falling back to archived parent IDs or opening unrelated held seats on failure),
delivers completed memory candidates to the leaf Reviewer, and composes/sends structured
terminal failure notices with answer classification.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.cli.pipeline.delivery_ledger import (
    has_master_enclosure,
    is_standalone_pipeline_receipt,
    receipt_report_path,
)
from agents_remember.cli.pipeline.intake import live_leaf_seat_receipt
from agents_remember.cli.pipeline.seat_store import first_str, is_closing_receipt
from agents_remember.cli.product_messages import (
    ProductMessage,
    product_message_limit,
    send_product_message,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.role_agents import RoleMessageCall
from agents_remember.models.role_launcher import RoleSelection

type CandidateSender = Callable[..., dict[str, Any]]


@dataclass(frozen=True, slots=True)
class ResolvedRecipient:
    """Live recipient lookup outcome (distinct from unreadable/missing/unopened states)."""

    state: str
    agent_id: str | None = None
    receipt_path: Path | None = None
    receipt: dict[str, Any] | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class CandidateArtifacts:
    """Artifacts carried in a candidate memory-review handoff."""

    code_tree: str
    memory_tree: str
    report_path: str
    message_id: str | None = None
    recipient_agent_id: str | None = None


def _holder_agent_id(receipt: Mapping[str, Any]) -> str | None:
    execution = receipt.get("execution")
    if (
        isinstance(execution, Mapping)
        and isinstance(execution.get("agentId"), str)
        and execution["agentId"]
    ):
        return execution["agentId"]
    agent_id = receipt.get("agentId")
    return agent_id if isinstance(agent_id, str) and agent_id else None


def _resolve_role_recipient(
    config: McpRuntimeConfig,
    selection_payload: Mapping[str, Any],
    label: str,
    *,
    allow_held: bool = True,
) -> ResolvedRecipient:
    from agents_remember.cli.role_launch_receipts import _receipt_path  # noqa: PLC0415

    try:
        seat_path = _receipt_path(config, RoleSelection.model_validate(dict(selection_payload)))
    except Exception as error:
        return ResolvedRecipient(
            state="unreadable", detail=f"{label} selection unreadable: {error}"
        )
    if not seat_path.is_file():
        return ResolvedRecipient(state="missing", detail=f"No live {label} receipt exists.")
    try:
        loaded = json.loads(seat_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return ResolvedRecipient(
            state="unreadable",
            detail=f"{label} receipt at {seat_path.as_posix()} is unreadable: {error}",
        )
    if (
        not isinstance(loaded, dict)
        or isinstance(loaded.get("retiredBy"), dict)
        or is_closing_receipt(loaded)
        or str(loaded.get("status") or "") == "rejected"
    ):
        return ResolvedRecipient(state="missing", detail=f"{label} seat is retired or closed.")
    if not allow_held and (
        loaded.get("status") == "held" or loaded.get("hostAgentExists") is False
    ):
        return ResolvedRecipient(
            state="unopened", detail=f"{label} seat is reserved/unopened; leaving it closed."
        )
    agent_id = _holder_agent_id(loaded)
    return (
        ResolvedRecipient(state="live", agent_id=agent_id, receipt_path=seat_path, receipt=loaded)
        if agent_id is not None
        else ResolvedRecipient(
            state="unreadable", detail=f"{label} receipt has no resolvable agentId."
        )
    )


def resolve_live_manager_recipient(
    config: McpRuntimeConfig, receipt: Mapping[str, Any]
) -> ResolvedRecipient:
    """Resolve current live Manager strictly from exact master selection."""
    selection = receipt.get("selection")
    if not isinstance(selection, Mapping) or not has_master_enclosure(receipt):
        return ResolvedRecipient(state="missing", detail="Receipt has no master selection.")
    return _resolve_role_recipient(
        config,
        {
            "role": "manager",
            "sprintDocumentRef": selection.get("sprintDocumentRef"),
            "masterDocumentRef": dict(selection["masterDocumentRef"]),
        },
        "Master Manager",
    )


def resolve_live_manager_id(config: McpRuntimeConfig, receipt: Mapping[str, Any]) -> str | None:
    """Resolve current live Manager for the master (never returning an archived parent)."""
    resolved = resolve_live_manager_recipient(config, receipt)
    return resolved.agent_id if resolved.state == "live" else None


def resolve_live_reviewer_recipient(
    config: McpRuntimeConfig, receipt: Mapping[str, Any], *, allow_held_seat: bool
) -> ResolvedRecipient:
    """Resolve the leaf's live Reviewer; never open an unrelated held Reviewer for failures."""
    selection = receipt.get("selection")
    if not isinstance(selection, Mapping):
        return ResolvedRecipient(state="missing", detail="Receipt has no leaf selection.")
    return _resolve_role_recipient(
        config,
        {
            "role": "reviewer",
            "sprintDocumentRef": selection.get("sprintDocumentRef"),
            "masterDocumentRef": selection.get("masterDocumentRef"),
            "taskDocumentRef": selection.get("taskDocumentRef"),
        },
        "Leaf Reviewer",
        allow_held=allow_held_seat,
    )


def _pending_delivery(
    reason: str,
    artifacts: CandidateArtifacts,
    *,
    recipient_id: str | None = None,
    manager_id: str | None = None,
) -> dict[str, Any]:
    pending: dict[str, Any] = {
        "state": "pending",
        "recipientRole": "reviewer",
        "reason": reason,
        "codeTree": artifacts.code_tree,
        "memoryTree": artifacts.memory_tree,
        "reportPath": artifacts.report_path,
    }
    if recipient_id:
        pending["recipientAgentId"] = recipient_id
    if manager_id:
        pending["reportingManagerAgentId"] = manager_id
    return {
        "handoffDelivered": False,
        "deliveryState": "pending",
        "recipientAgentId": recipient_id,
        "pendingDelivery": pending,
    }


def _interpret_delivery_answer(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    reviewer_id: str,
    answer: Mapping[str, Any],
    artifacts: CandidateArtifacts,
) -> dict[str, Any]:
    status = str(answer.get("status") or "")
    if status == "accepted":
        return {
            "handoffDelivered": True,
            "deliveryState": "delivered",
            "recipientAgentId": reviewer_id,
            "pendingDelivery": None,
        }
    if status in {"held", "permission-pending"}:
        held_id = answer.get("heldMessageId")
        dstate = (
            "permission-pending"
            if status == "permission-pending"
            or str(answer.get("heldReason") or "") == "permission-pending"
            else "queued"
        )
        return {
            "handoffDelivered": False,
            "deliveryState": dstate,
            "recipientAgentId": reviewer_id,
            "heldMessageId": held_id,
            "pendingDelivery": {
                "state": dstate,
                "recipientRole": "reviewer",
                "recipientAgentId": reviewer_id,
                "heldMessageId": held_id,
                "reason": str(
                    answer.get("detail")
                    or "Reviewer seat held the candidate message for delivery when ready."
                ),
                "codeTree": artifacts.code_tree,
                "memoryTree": artifacts.memory_tree,
                "reportPath": artifacts.report_path,
            },
        }
    return _pending_delivery(
        str(answer.get("detail") or f"Reviewer delivery answered {status!r}."),
        artifacts,
        recipient_id=reviewer_id,
        manager_id=resolve_live_manager_id(config, receipt),
    )


def deliver_candidate_artifacts_to_reviewer(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    artifacts: CandidateArtifacts,
    *,
    recipient_agent_id: str | None = None,
) -> dict[str, Any]:
    """Deliver completed memory candidate directly to the leaf's live Reviewer seat."""
    from agents_remember.cli.paseo_role_tools import send_role_message  # noqa: PLC0415
    from agents_remember.cli.pipeline.process_control import (  # noqa: PLC0415
        pipeline_receipt_environment,
    )

    raw_pinned = (
        recipient_agent_id if recipient_agent_id is not None else artifacts.recipient_agent_id
    )
    pinned = raw_pinned.strip() if isinstance(raw_pinned, str) and raw_pinned.strip() else None
    if pinned is not None:
        reviewer_id = pinned
    else:
        selection = receipt.get("selection")
        if not isinstance(selection, Mapping):
            return _pending_delivery("The pipeline receipt has no leaf selection.", artifacts)
        reviewer_pair = live_leaf_seat_receipt(config, selection, "reviewer")
        resolved_id = _holder_agent_id(reviewer_pair[1]) if reviewer_pair else None
        if resolved_id is None:
            if reviewer_pair is None and is_standalone_pipeline_receipt(receipt):
                return {
                    "handoffDelivered": False,
                    "deliveryState": "not-applicable",
                    "recipientAgentId": None,
                    "pendingDelivery": None,
                }
            reason = (
                "No live Reviewer seat exists on this leaf."
                if reviewer_pair is None
                else "The leaf Reviewer receipt has no resolvable agentId."
            )
            return _pending_delivery(
                reason, artifacts, manager_id=resolve_live_manager_id(config, receipt)
            )
        reviewer_id = resolved_id
    leaf_id = str((receipt.get("pipelineLaunchSpec") or {}).get("leafId") or "")
    text = (
        f"Guided curation candidate ready for memory review ({leaf_id}): "
        f"codeTree={artifacts.code_tree} memoryTree={artifacts.memory_tree} "
        f"report={artifacts.report_path}. "
        "Review the memory candidate and record your canonical memoryReviewState verdict."
    )
    try:
        answer = send_role_message(
            config,
            RoleMessageCall(text=text, agent_id=reviewer_id),
            environment=pipeline_receipt_environment(receipt),
            message_id=artifacts.message_id,
        )
    except Exception as error:
        pending = _pending_delivery(
            f"Direct delivery to Reviewer failed: {error}",
            artifacts,
            recipient_id=reviewer_id,
            manager_id=resolve_live_manager_id(config, receipt),
        )
        pending["deliveryState"] = "uncertain"
        if isinstance(pending.get("pendingDelivery"), dict):
            pending["pendingDelivery"]["state"] = "uncertain"
        return pending
    return _interpret_delivery_answer(config, receipt, reviewer_id, answer, artifacts)


def deliver_candidate_to_reviewer(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    *,
    code_tree: str,
    memory_tree: str,
    report_path: str,
) -> dict[str, Any]:
    """Deliver completed memory candidate directly to the leaf's live Reviewer seat."""
    return deliver_candidate_artifacts_to_reviewer(
        config,
        receipt,
        CandidateArtifacts(code_tree, memory_tree, report_path),
    )


def compose_failure_notice(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    intent: Mapping[str, Any],
    recipient_receipt: dict[str, Any],
) -> tuple[str, str]:
    """Compose compact wake text and full body for a terminal pipeline failure notice."""
    spec, outcome = receipt.get("pipelineLaunchSpec") or {}, receipt.get("pipelineOutcome") or {}
    stop = first_str(intent.get("stopReason"), receipt.get("stopReason"), default="failed")
    internal = first_str(intent.get("internalReason"), default=stop)
    choices = receipt.get("choices")
    model_ch = choices.get("model") if isinstance(choices, Mapping) else None
    obs_model = first_str(
        model_ch.get("observedValue") if isinstance(model_ch, Mapping) else None,
        spec.get("profileModel"),
        default="unknown",
    )
    leaf_id = first_str(spec.get("leafId"), default="unknown-leaf")
    agent_id, req_id = first_str(receipt.get("agentId")), first_str(receipt.get("requestId"))
    rround = int(intent.get("repairRound") or receipt.get("repairRound") or 1)
    raw_rev = (
        intent.get("reviewRound")
        if intent.get("reviewRound") is not None
        else outcome.get("reviewRound")
    )
    if raw_rev is None:
        handled = receipt.get("repairTriggersHandled")
        if isinstance(handled, list) and handled and isinstance(handled[-1], Mapping):
            raw_rev = handled[-1].get("reviewRound")
    rev_round = raw_rev if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) else None
    surviving = first_str(intent.get("survivingWork"), outcome.get("survivingWork"))
    profile = first_str(receipt.get("pipelineProfile"), spec.get("profileName"), default="unknown")
    stage = first_str(intent.get("lastStage"), outcome.get("lastStage"), default="unknown")
    raw_detail = " ".join(first_str(intent.get("detail"), receipt.get("detail")).split())
    detail = raw_detail if len(raw_detail) <= 240 else raw_detail[:237].rstrip() + "..."
    flushed, inner_ok = outcome.get("evidenceFlushed"), outcome.get("innerSeatsArchived")
    report = first_str(intent.get("reportPath"), receipt_report_path(receipt), default="none")
    stderr_log = first_str(receipt.get("runnerStderrLog"), default="none")
    unstructured = "unstructured_review_directives" in {stop, internal}
    formal_required = "formal_verification_required" in {stop, internal}
    if first_str(intent.get("recipientRole"), default="manager") == "reviewer":
        if formal_required:
            guidance = (
                "Formal verification required before publishing a memory candidate; "
                "coordinate a full-capability Curator step_up via Manager."
            )
        elif unstructured:
            guidance = (
                "Remaining findings lack typed RepairDirectives; record typed RepairDirectives "
                "on each remaining finding or coordinate a hosted Curator step_up via Manager."
            )
        else:
            guidance = (
                "Curation stopped before publishing a memory candidate (see stage/detail and "
                "report); Manager has been notified to retry or step up."
            )
    else:
        opt = (
            "have Reviewer record typed RepairDirectives on remaining findings, or "
            if unstructured
            else ""
        )
        step_reason = (
            "formal verification requires a full-capability Curator seat"
            if formal_required
            else "<reason>"
        )
        guidance = (
            f"Recovery options: {opt}run role_start(role='curator', step_up='{step_reason}') "
            f"to step up, or replace with replacesAgentId={agent_id}. "
            "No automatic review or step_up was triggered."
        )
    rev_line = f"\n- reviewRound: {rev_round}" if rev_round is not None else ""
    surv_line = f"\n- survivingWork: {surviving}" if surviving else ""
    rev_tag = f", reviewRound={rev_round}" if rev_round is not None else ""
    surv_tag = f" Surviving: {surviving}." if surviving else ""
    full_body = (
        f"Guided-pipeline Curator stopped on {leaf_id} (round {rround}{rev_tag}):\n"
        f"- Curator agentId: {agent_id}\n- requestId: {req_id}\n"
        f"- profile / observed model: {profile} / {obs_model}\n"
        f"- stopReason / internalReason: {stop} / {internal}\n- lastStage: {stage}"
        f"{rev_line}{surv_line}\n"
        f"- cleanup: evidenceFlushed={flushed}, innerSeatsArchived={inner_ok}\n"
        f"- detail: {raw_detail}\n- report: {report}\n- stderrLog: {stderr_log}\n- action: {guidance}"
    )
    compact = (
        f"Curator pipeline stopped on {leaf_id} (round {rround}{rev_tag}, agent {agent_id}, "
        f"req {req_id}, {profile}/{obs_model}): stop={stop} (internal={internal}, stage={stage}, "
        f"flushed={flushed}, innerArchived={inner_ok}). {detail}{surv_tag} "
        f"Report: {report} | Log: {stderr_log}. {guidance}"
    )
    limit = product_message_limit(config, recipient_receipt)
    if len(compact) <= limit:
        return compact, full_body
    short = (
        f"Curator pipeline stopped on {leaf_id} (r{rround}{rev_tag}, {stop}/{internal}, "
        f"stage={stage}, agent {agent_id[:8]}): {guidance}"
    )
    return (
        short if len(short) <= limit else short[: max(1, limit - 3)].rstrip() + "..."
    ), full_body


def classify_product_answer(
    answer: Mapping[str, Any], *, recipient_role: str
) -> tuple[str, str, str | None]:
    """Map a ``send_product_message`` response to ``(intent_state, detail, held_message_id)``."""
    status = str(answer.get("status") or "")
    detail = str(answer.get("detail") or f"Product message answered {status!r}.")
    held_id = answer.get("heldMessageId")
    held_str = held_id if isinstance(held_id, str) and held_id else None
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
    return (
        ("pending", detail, None)
        if refusal in {"host-unreachable", "recipient-busy"}
        else ("refused", detail, None)
    )


def send_candidate_handoff(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    intent: Mapping[str, Any],
    *,
    recipient_agent_id: str | None = None,
    candidate_sender: CandidateSender | None = None,
) -> tuple[str, str, str | None]:
    """Send one candidate handoff intent and classify its durable delivery state."""
    ct = str(intent.get("codeTree") or "")
    mt = str(intent.get("memoryTree") or "")
    rp = str(intent.get("reportPath") or "")
    delivery_id = first_str(intent.get("deliveryId")) or None
    pinned_id = recipient_agent_id or first_str(intent.get("recipientAgentId")) or None
    if candidate_sender is not None and candidate_sender is not deliver_candidate_to_reviewer:
        answer = candidate_sender(config, receipt, code_tree=ct, memory_tree=mt, report_path=rp)
    else:
        answer = deliver_candidate_artifacts_to_reviewer(
            config,
            receipt,
            CandidateArtifacts(ct, mt, rp, message_id=delivery_id, recipient_agent_id=pinned_id),
            recipient_agent_id=pinned_id,
        )
    dstate = str(answer.get("deliveryState") or "pending")
    reason = str((answer.get("pendingDelivery") or {}).get("reason") or f"Delivery state={dstate}")
    held_id = answer.get("heldMessageId")
    held_str = held_id if isinstance(held_id, str) and held_id else None
    return {
        "delivered": ("accepted", "Candidate delivered to Reviewer.", None),
        "not-applicable": ("settled", "not-applicable", None),
        "queued": ("held", reason, held_str),
        "permission-pending": ("permission-pending", reason, held_str),
        "uncertain": ("uncertain", reason, None),
    }.get(dstate, ("pending", reason, None))


def send_failure_notice(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    intent: Mapping[str, Any],
    recipient: ResolvedRecipient,
    delivery_id: str,
) -> tuple[str, str, str | None]:
    """Send one terminal failure product message and classify its delivery state."""
    assert recipient.agent_id and recipient.receipt_path and recipient.receipt
    text, body = compose_failure_notice(config, receipt, intent, recipient.receipt)
    answer = send_product_message(
        config,
        ProductMessage(
            recipient_agent_id=recipient.agent_id,
            receipt_path=recipient.receipt_path,
            receipt=recipient.receipt,
            leaf=str((receipt.get("pipelineLaunchSpec") or {}).get("leafId") or ""),
            text=text,
            body=body,
            message_id=delivery_id,
            suppress_undelivered_on_transient=True,
        ),
    )
    return classify_product_answer(answer, recipient_role=str(intent.get("recipientRole") or ""))


__all__ = [
    "CandidateArtifacts",
    "CandidateSender",
    "ResolvedRecipient",
    "classify_product_answer",
    "compose_failure_notice",
    "deliver_candidate_artifacts_to_reviewer",
    "deliver_candidate_to_reviewer",
    "resolve_live_manager_id",
    "resolve_live_manager_recipient",
    "resolve_live_reviewer_recipient",
    "send_candidate_handoff",
    "send_failure_notice",
]
