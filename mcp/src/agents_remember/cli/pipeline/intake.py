"""Canonical code-PASS intake and held guided-pipeline Curator seat opening.

Authenticates code-lane PASS evidence exclusively from canonical ``TaskDocument.reviewState``
(and ``routeReview`` when present) without parsing verdict Markdown, preflights held-seat
wakes, classifies direct launches, and opens held guided-pipeline Curator seats through
``PipelineSeatStore``, ``observer_session``, and ``process_control``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from pydantic import ValidationError

from agents_remember.application.role_launch_context import RoleLaunchContext
from agents_remember.application.task_docs.task_doc_route_review import (
    candidate_identity_for_review,
)
from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.pipeline import (
    formal_routing,
    observer_journal,
    observer_session,
    seat_store,
)
from agents_remember.cli.pipeline.process_control import (
    PipelineSpawnOptions,
    spawn_pipeline_worker,
)
from agents_remember.cli.role_activity import publish_receipt_role_agent
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.knowledge_files import assumptions as _asm
from agents_remember.models.role_agents import RoleMessageCall
from agents_remember.models.role_launcher import RoleSelection
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks import route_review as _rr
from agents_remember.tasks.document_refs import TaskDocumentTopology
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

if TYPE_CHECKING:
    from agents_remember.cli.role_held_messages import _DrainBatch

INTAKE_REVIEWER_CHECKED = "reviewer-checked"
INTAKE_STANDALONE_DASHBOARD = "standalone-dashboard"
DELIVERED_AS_TRIGGER = "delivered-as-trigger"


class PipelineIntakeError(seat_store.PipelineError):
    """Raised when checked Reviewer intake evidence is missing, stale, or mismatched."""


@dataclass(frozen=True, slots=True)
class CodePassEvidence:
    """Verified canonical code-lane PASS evidence for one leaf."""

    round_number: int
    verdict_ref: str
    verdict_path: str
    candidate_identity: str
    reviewer_agent_id: str | None
    producer_list_checked: bool
    worker_assumptions_state: _asm.AssumptionGapState = "absent"
    reviewer_assumptions_state: _asm.AssumptionGapState = "absent"
    worker_assumptions: _asm.ProducerAssumptionAccount | None = None
    reviewer_assumptions: _asm.ProducerAssumptionAccount | None = None

    def to_dict(self) -> dict[str, Any]:
        w_acc, r_acc = self.worker_assumptions, self.reviewer_assumptions
        return {
            "round": self.round_number,
            "verdictRef": self.verdict_ref,
            "verdictPath": self.verdict_path,
            "candidateIdentity": self.candidate_identity,
            "reviewerAgentId": self.reviewer_agent_id,
            "producerListChecked": self.producer_list_checked,
            "workerAssumptionsState": self.worker_assumptions_state,
            "reviewerAssumptionsState": self.reviewer_assumptions_state,
            "workerAssumptionsCount": len(w_acc.entries) if w_acc is not None else 0,
            "reviewerAssumptionsCount": len(r_acc.entries) if r_acc is not None else 0,
        }


@dataclass(frozen=True, slots=True)
class IntakeCheckContext:
    """Optional Reviewer receipt and trigger messages for held-seat intake verification."""

    reviewer_receipt: Mapping[str, Any] | None = None
    trigger_messages: Sequence[Mapping[str, Any]] | None = None
    require_reviewer_sender: bool = False


def _preflight_refusal(agent_id: str, detail: str, next_action: str) -> dict[str, Any]:
    return {
        "ok": False,
        "status": "refused",
        "refusal": "scope-check-failed",
        "recipientAgentId": agent_id,
        "detail": detail,
        "nextAction": next_action,
    }


def _receipt_holder_id(receipt: Mapping[str, Any] | None) -> str | None:
    if not isinstance(receipt, Mapping):
        return None
    execution = receipt.get("execution")
    if (
        isinstance(execution, Mapping)
        and isinstance(execution.get("agentId"), str)
        and execution["agentId"]
    ):
        return execution["agentId"]
    agent_id = receipt.get("agentId")
    return agent_id if isinstance(agent_id, str) and agent_id else None


def _contract_path_from_receipt(receipt: Mapping[str, Any]) -> str | None:
    spec = receipt.get("pipelineLaunchSpec")
    raw = spec.get("contractPath") if isinstance(spec, Mapping) else None
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def inspect_leaf_seat_receipt(
    config: McpRuntimeConfig, selection: RoleSelection | Mapping[str, Any], role: str
) -> tuple[str, tuple[Path, dict[str, Any]] | str | None]:
    """Classify a leaf seat receipt as live, absent, or unreadable."""
    from agents_remember.cli.role_launch_receipts import _read_receipt, _receipt_path  # noqa: PLC0415

    if isinstance(selection, RoleSelection):
        sel = RoleSelection(
            role=role,
            sprintDocumentRef=selection.sprint_document_ref,
            masterDocumentRef=selection.master_document_ref,
            taskDocumentRef=selection.task_document_ref,
        )
    else:
        sel = RoleSelection.model_validate({**dict(selection), "role": role})
    try:
        path = _receipt_path(config, sel)
        receipt = _read_receipt(path)
    except HTTPException as error:
        return ("unreadable", error.detail if isinstance(error.detail, str) else str(error.detail))
    except (OSError, ValueError) as error:
        return ("unreadable", str(error))
    if (
        receipt is None
        or isinstance(receipt.get("retiredBy"), dict)
        or seat_store.is_closing_receipt(receipt)
        or str(receipt.get("status")) == "rejected"
    ):
        return ("absent", None)
    return ("live", (path, receipt))


def live_leaf_seat_receipt(
    config: McpRuntimeConfig, selection: RoleSelection | Mapping[str, Any], role: str
) -> tuple[Path, dict[str, Any]] | None:
    """Return ``(path, receipt)`` for an unretired, non-closing ``role`` seat on the same leaf."""
    state, payload = inspect_leaf_seat_receipt(config, selection, role)
    return payload if state == "live" and isinstance(payload, tuple) else None


def resolve_verdict_file(
    verdict_ref: str, contract: WorktreeContract, task_dir: Path
) -> Path | None:
    """Resolve a recorded ``verdictRef`` to an existing regular file under admitted roots."""
    cleaned = verdict_ref.strip()
    if not cleaned:
        return None
    candidate = Path(cleaned)
    if candidate.is_absolute():
        return candidate if candidate.is_file() else None
    if cleaned.startswith("role-reports/"):
        pairs = [(contract.worktree_group / "role-reports", cleaned[len("role-reports/") :])]
    elif cleaned.startswith("notes/reports/"):
        rel = cleaned[len("notes/reports/") :]
        pairs = [
            (task_dir / "notes" / "reports", rel),
            (contract.worktree_group / "role-reports", rel),
        ]
    else:
        pairs = [(contract.worktree_group, cleaned), (task_dir, cleaned)]
    for base, rel in pairs:
        resolved_base = base.resolve()
        path = (resolved_base / rel).resolve()
        if path.is_relative_to(resolved_base) and path.is_file():
            return path
    return None


def _validate_assumption_account(
    account: _asm.ProducerAssumptionAccount | None, *, label: str
) -> None:
    if account is None:
        return
    try:
        _asm.ProducerAssumptionAccount.model_validate(account)
    except ValidationError as error:
        raise PipelineIntakeError(f"Canonical {label} failed validation: {error}") from error


def _validate_latest_code_round(latest: _rr.ReviewRound) -> tuple[int, str]:
    if latest.kind != "code":
        raise PipelineIntakeError(
            f"Latest code review round {latest.round} has kind={latest.kind!r}; expected 'code'."
        )
    if not isinstance(latest.verdict, str) or latest.verdict not in _rr.PASSING_VERDICTS:
        raise PipelineIntakeError(
            f"Latest code review round {latest.round} lacks a passing canonical verdict "
            f"(verdict={latest.verdict!r}); record verdict='pass' or 'pass-with-notes' via task_doc."
        )
    if latest.producerChecksConfirmed is not True:
        raise PipelineIntakeError(
            f"Latest code review round {latest.round} lacks canonical producerChecksConfirmed=True."
        )
    _validate_assumption_account(latest.assumptions, label=f"round {latest.round} assumptions")
    verdict_ref = _rr.usable_verdict_ref(latest.verdictRef)
    if verdict_ref is None:
        raise PipelineIntakeError(
            f"Latest code review round {latest.round} has no usable verdictRef; an empty or invalid reference does not prove PASS."
        )
    return latest.round, verdict_ref


def validate_canonical_code_pass_state(
    review_state: _rr.ReviewState | None,
    route_review: _rr.RouteReviewRecord | None = None,
    *,
    worker_assumptions: _asm.ProducerAssumptionAccount | None = None,
) -> tuple[int, str]:
    """Validate canonical code-lane PASS authority (shared by intake and detached execution)."""
    if review_state is None or review_state.round < 1 or not review_state.recordedRounds:
        raise PipelineIntakeError(
            "Code review has not recorded a completed PASS round on this leaf yet."
        )
    if review_state.pending:
        raise PipelineIntakeError(
            f"Code review round {review_state.round} is still pending; cannot start guided curation."
        )
    if review_state.remainingFindingIds:
        raise PipelineIntakeError(
            "Code review still has open findings: " + ", ".join(review_state.remainingFindingIds)
        )
    _validate_assumption_account(worker_assumptions, label="workerAssumptions")
    round_num, verdict_ref = _validate_latest_code_round(review_state.recordedRounds[-1])
    if route_review is not None and route_review.verdict not in _rr.PASSING_VERDICTS:
        raise PipelineIntakeError(
            f"Canonical routeReview verdict is {route_review.verdict!r}; expected 'pass' or 'pass-with-notes'."
        )
    return round_num, verdict_ref


def _validate_review_state_pass(
    state: _rr.ReviewState | None,
    route_review: _rr.RouteReviewRecord | None = None,
    *,
    worker_assumptions: _asm.ProducerAssumptionAccount | None = None,
) -> tuple[int, str, str]:
    round_num, verdict_ref = validate_canonical_code_pass_state(
        state, route_review, worker_assumptions=worker_assumptions
    )
    assert state is not None
    candidate_id = getattr(state, "candidateIdentity", None)
    if not isinstance(candidate_id, str) or not candidate_id.strip():
        raise PipelineIntakeError(
            "Code reviewState has no recorded candidateIdentity; cannot verify the reviewed code tree."
        )
    return round_num, verdict_ref, candidate_id


def _verify_reviewer_trigger_messages(
    messages: Sequence[Mapping[str, Any]], *, reviewer_id: str | None, verdict_ref: str
) -> None:
    if not messages:
        raise PipelineIntakeError("No Reviewer intake message was supplied to open the held seat.")
    if reviewer_id is None:
        raise PipelineIntakeError(
            "No live checked Reviewer seat exists on this leaf to authorize held Curator intake."
        )
    sender_matched = False
    verdict_referenced = False
    verdict_name = Path(verdict_ref).name
    for row in messages:
        sender = row.get("senderAgentId") or row.get("sender_agent_id")
        role = row.get("senderRole") or row.get("sender_role")
        text = str(row.get("text") or "")
        if sender == reviewer_id or (role == "reviewer" and sender is None):
            sender_matched = True
            if verdict_ref in text or (verdict_name and verdict_name in text):
                verdict_referenced = True
    if not sender_matched:
        raise PipelineIntakeError(
            f"Held guided-pipeline Curator requires checked intake from the leaf's live Reviewer "
            f"(agent {reviewer_id}); a premature or non-Reviewer wake cannot start Stage 0."
        )
    if not verdict_referenced:
        raise PipelineIntakeError(
            f"Reviewer intake message must cite the verified PASS verdict ({verdict_ref!r}); "
            "generic Reviewer messages cannot start Stage 0."
        )


def verify_code_pass_evidence(
    config: McpRuntimeConfig,
    task_ref: TaskDocumentRef,
    contract: WorktreeContract,
    check: IntakeCheckContext | None = None,
) -> CodePassEvidence:
    """Verify canonical code PASS evidence from TaskDocument.reviewState and live candidateIdentity."""
    resolved = TaskDocumentTopology(Path(config.coordination_root)).resolve(task_ref)
    doc = resolved.document
    round_num, verdict_ref, recorded_identity = _validate_review_state_pass(
        doc.reviewState, doc.routeReview, worker_assumptions=doc.workerAssumptions
    )
    assert doc.reviewState is not None
    reviewer_assumptions = doc.reviewState.recordedRounds[-1].assumptions
    live_identity = candidate_identity_for_review(
        config, contract, contract.repo_name, {"reviewKind": "code"}
    )
    if not live_identity or live_identity != recorded_identity:
        raise PipelineIntakeError(
            "Live code candidateIdentity does not match the recorded code reviewState "
            f"(recorded={recorded_identity!r}, live={live_identity!r})."
        )
    verdict_path = resolve_verdict_file(verdict_ref, contract, resolved.path.parent)
    if verdict_path is None:
        raise PipelineIntakeError(
            f"Code review verdictRef {verdict_ref!r} does not resolve to an existing file."
        )
    if contract.memory_worktree is None or not contract.memory_worktree.is_dir():
        raise PipelineIntakeError("The leaf enclosure memory worktree is missing or unreadable.")
    ctx = check or IntakeCheckContext()
    reviewer_id = _receipt_holder_id(ctx.reviewer_receipt)
    if ctx.require_reviewer_sender:
        _verify_reviewer_trigger_messages(
            ctx.trigger_messages or (), reviewer_id=reviewer_id, verdict_ref=verdict_ref
        )
    return CodePassEvidence(
        round_number=round_num,
        verdict_ref=verdict_ref,
        verdict_path=verdict_path.as_posix(),
        candidate_identity=live_identity,
        reviewer_agent_id=reviewer_id,
        producer_list_checked=True,
        worker_assumptions_state=_asm.assumption_account_state(doc.workerAssumptions),
        reviewer_assumptions_state=_asm.assumption_account_state(reviewer_assumptions),
        worker_assumptions=doc.workerAssumptions,
        reviewer_assumptions=reviewer_assumptions,
    )


def _verify_held_trigger(
    config: McpRuntimeConfig, receipt: Mapping[str, Any], messages: Sequence[Mapping[str, Any]]
) -> CodePassEvidence:
    selection = receipt.get("selection")
    contract_raw = _contract_path_from_receipt(receipt)
    task_ref_raw = selection.get("taskDocumentRef") if isinstance(selection, Mapping) else None
    if (
        not isinstance(selection, Mapping)
        or not isinstance(task_ref_raw, dict)
        or contract_raw is None
    ):
        raise PipelineIntakeError(
            "The held guided-pipeline seat lacks launch or leaf selection data."
        )
    try:
        contract = load_contract(Path(contract_raw))
    except Exception as error:
        raise PipelineIntakeError(
            f"Guided-pipeline Curator contract could not be loaded: {error}"
        ) from error
    reviewer_pair = live_leaf_seat_receipt(config, selection, "reviewer")
    ctx = IntakeCheckContext(
        reviewer_receipt=reviewer_pair[1] if reviewer_pair else None,
        trigger_messages=messages,
        require_reviewer_sender=True,
    )
    return verify_code_pass_evidence(
        config, TaskDocumentRef.model_validate(task_ref_raw), contract, ctx
    )


def preflight_held_pipeline_intake(
    config: McpRuntimeConfig,
    sender: StartingAgent | None,
    recipient_receipt: Mapping[str, Any],
    message_text: str,
) -> dict[str, Any] | None:
    """Refuse premature/non-Reviewer wake to a held pipeline seat before filing any message."""
    agent_id = str(recipient_receipt.get("agentId") or "")
    trigger = [
        {
            "senderAgentId": getattr(sender, "agent_id", None),
            "senderRole": getattr(sender, "role", None),
            "text": message_text,
        }
    ]
    try:
        _verify_held_trigger(config, recipient_receipt, trigger)
    except PipelineIntakeError as error:
        return _preflight_refusal(
            agent_id,
            f"Guided-pipeline Curator intake refused: {error}",
            "Record a passing code review round with producerChecksConfirmed=True and send a "
            "Reviewer message citing the PASS verdictRef.",
        )
    return formal_routing.held_preflight_refusal(config, recipient_receipt, agent_id)


def determine_direct_start_intake(
    config: McpRuntimeConfig,
    context: RoleLaunchContext,
    contract: WorktreeContract,
    *,
    started_by: StartingAgent | None,
) -> tuple[str, dict[str, Any]]:
    """Classify direct start as ``reviewer-checked`` (enforced) or ``standalone-dashboard``."""
    if context.effective_task is None:
        raise HTTPException(
            status_code=409, detail="Guided curation pipeline requires a leaf task selection."
        )
    formal_routing.require_no_formal_surface_for_task(context.effective_task.document, contract)
    selection = {
        "role": "curator",
        "sprintDocumentRef": (
            context.sprint.ref.model_dump(mode="json") if context.sprint else None
        ),
        "masterDocumentRef": (
            context.master.ref.model_dump(mode="json") if context.master else None
        ),
        "taskDocumentRef": context.effective_task.ref.model_dump(mode="json"),
    }
    rev_state, rev_payload = inspect_leaf_seat_receipt(config, selection, "reviewer")
    if rev_state == "unreadable":
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot classify direct Curator start because the leaf Reviewer receipt is "
                f"unreadable ({rev_payload}); reconcile the Reviewer receipt first."
            ),
        )
    reviewer_pair = rev_payload if rev_state == "live" and isinstance(rev_payload, tuple) else None
    if reviewer_pair is None and started_by is None:
        return INTAKE_STANDALONE_DASHBOARD, {
            "mode": INTAKE_STANDALONE_DASHBOARD,
            "disclosed": (
                "Standalone Dashboard launch on a vacant leaf with no Reviewer seat; "
                "code PASS was not Reviewer-checked."
            ),
        }
    try:
        evidence = verify_code_pass_evidence(
            config,
            context.effective_task.ref,
            contract,
            IntakeCheckContext(
                reviewer_receipt=reviewer_pair[1] if reviewer_pair else None,
                require_reviewer_sender=False,
            ),
        )
    except PipelineIntakeError as error:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot start guided-pipeline Curator before checked code PASS: {error}",
        ) from error
    return INTAKE_REVIEWER_CHECKED, evidence.to_dict()


def _verify_held_pipeline_batch(
    batch: _DrainBatch, messages: Sequence[Mapping[str, Any]]
) -> tuple[CodePassEvidence | None, dict[str, Any] | None]:
    try:
        return _verify_held_trigger(batch.config, batch.receipt, messages), None
    except PipelineIntakeError as error:
        return None, {
            "outcome": "cannot-open",
            "detail": f"Guided-pipeline Curator intake refused: {error}",
        }


def _rollback_starting_to_held(
    batch: _DrainBatch,
    starting_snapshot: Mapping[str, Any],
    *,
    error: observer_journal.ObserverAttachError | None = None,
) -> None:
    guard = seat_store.SeatIdentityGuard.from_receipt(
        starting_snapshot, expected_statuses=("starting",), require_no_process=True
    )
    snap_obs = seat_store.ObserverState.from_receipt(starting_snapshot)

    def _revert(current: dict[str, Any]) -> dict[str, Any]:
        obs = seat_store.ObserverState.from_receipt(current)
        updated = {**current, "status": "held", "updatedAt": seat_store.now_iso()}
        updated.pop("startingAt", None)
        if obs.status == "create_uncertain":
            obs.apply_to_receipt(updated)
        elif snap_obs.status == "create_uncertain":
            snap_obs.apply_to_receipt(updated)
        elif error is not None and error.create_uncertain:
            seat_store.ObserverState(
                "create_uncertain",
                error.attempt_id or obs.attempt_id,
                obs.journal_path,
                obs.binding_path,
            ).apply_to_receipt(updated)
        return updated

    res = seat_store.PipelineSeatStore.transition(
        batch.path, guard, _revert, touch_updated_at=False
    )
    if res.committed and res.receipt is not None:
        publish_receipt_role_agent(batch.config, res.receipt)


def open_held_pipeline_seat(batch: _DrainBatch) -> dict[str, Any]:
    """Open a held guided-pipeline Curator seat after closing fence & checked Reviewer intake."""
    from agents_remember.cli import role_held_messages as _rhm  # noqa: PLC0415
    from agents_remember.cli import role_held_store as _rhs  # noqa: PLC0415

    messages = _rhm._confirmed(batch)
    with _rhs.open_held_store(batch.ref) as transaction:
        if seat_store.is_closing_receipt(transaction.receipt):
            raise _rhs.HeldSeatClosed(batch.agent_id, "closed")
    evidence, refusal = _verify_held_pipeline_batch(batch, messages)
    if refusal is not None or evidence is None:
        _rhs._release_claim(batch.ref, batch.claim)
        return refusal or {"outcome": "cannot-open", "detail": "Pipeline intake failed."}
    if (formal_refusal := formal_routing.refuse_held_open_if_formal(batch)) is not None:
        _rhs._release_claim(batch.ref, batch.claim)
        return formal_refusal

    guard = seat_store.SeatIdentityGuard.from_receipt(
        batch.receipt, expected_statuses=("held",), require_no_process=True
    )

    def _to_starting(current: dict[str, Any]) -> dict[str, Any]:
        if _rhs.receipt_is_closed(current):
            raise _rhs.HeldSeatClosed(batch.agent_id, "closed")
        now_starting = seat_store.now_iso()
        return {
            **current,
            "status": "starting",
            "startingAt": now_starting,
            "intakeMode": INTAKE_REVIEWER_CHECKED,
            "intakeEvidence": evidence.to_dict(),
            "updatedAt": now_starting,
        }

    tx = seat_store.PipelineSeatStore.transition(
        batch.path, guard, _to_starting, touch_updated_at=False
    )
    if not tx.committed or tx.receipt is None:
        if tx.reason in {"closing", "retired", "missing"}:
            raise _rhs.HeldSeatClosed(batch.agent_id, "closed")
        _rhs._release_claim(batch.ref, batch.claim)
        return {"outcome": "open-failed", "detail": f"Cannot open held seat: {tx.reason}"}
    starting_snapshot = tx.receipt
    publish_receipt_role_agent(batch.config, starting_snapshot)

    try:
        observer = observer_session.ensure_pipeline_observer(
            batch.config, batch.path, starting_snapshot, intake_mode=INTAKE_REVIEWER_CHECKED
        )
        attached = observer_session.commit_observer_attachment_to_receipt(
            batch.config, batch.path, starting_snapshot, observer
        )
    except observer_journal.ObserverAttachError as error:
        _rollback_starting_to_held(batch, starting_snapshot, error=error)
        _rhs._release_claim(batch.ref, batch.claim)
        return {"outcome": "open-failed", "detail": str(error)}

    ev_round = evidence.round_number or 1
    observer_journal.emit_journal_event_for_receipt(
        attached,
        "message_received",
        senderRole="reviewer",
        senderAgentId=evidence.reviewer_agent_id or "",
        verdict="code-pass",
        reviewRound=ev_round,
        detail=f"Reviewer code PASS round {ev_round} verified; starting curation.",
    )
    spawn = spawn_pipeline_worker(
        batch.config, batch.path, attached, PipelineSpawnOptions(mode="opened_held")
    )
    if not spawn.ok:
        _rhs._release_claim(batch.ref, batch.claim)
        return {
            "outcome": "open-failed",
            "detail": f"Failed to start guided curation pipeline: {spawn.error}",
        }
    _rhm._stage_batch_ends(batch, messages, DELIVERED_AS_TRIGGER)
    removed = _rhs._remove_ids(batch.ref, {row["id"] for row in messages}, batch.claim)
    final_receipt = spawn.receipt or attached
    agent_id = str(final_receipt.get("agentId") or batch.agent_id)
    opened_exec = final_receipt.get("execution") or {
        "kind": seat_store.GUIDED_PIPELINE_EXECUTION_KIND,
        "agentId": agent_id,
    }
    return {
        "outcome": "opened",
        "detail": (
            "Guided-pipeline Curator verified Reviewer code PASS intake and started detached "
            "curation."
        ),
        "ended": removed,
        "how": DELIVERED_AS_TRIGGER,
        "execution": opened_exec,
        "applied": {},
    }


def handle_pipeline_role_message(
    config: McpRuntimeConfig,
    call: RoleMessageCall,
    sender: StartingAgent | None,
    recipient_path: Path,
    recipient_receipt: dict[str, Any],
) -> dict[str, Any]:
    """Handle ``role_message`` addressed to a non-held guided-pipeline Curator seat."""
    from agents_remember.cli.pipeline.repair import handle_pipeline_completed_message  # noqa: PLC0415

    return handle_pipeline_completed_message(
        config, call, sender, recipient_path, recipient_receipt
    )


__all__ = [
    "DELIVERED_AS_TRIGGER",
    "INTAKE_REVIEWER_CHECKED",
    "INTAKE_STANDALONE_DASHBOARD",
    "CodePassEvidence",
    "IntakeCheckContext",
    "PipelineIntakeError",
    "determine_direct_start_intake",
    "handle_pipeline_role_message",
    "inspect_leaf_seat_receipt",
    "live_leaf_seat_receipt",
    "open_held_pipeline_seat",
    "preflight_held_pipeline_intake",
    "resolve_verdict_file",
    "validate_canonical_code_pass_state",
    "verify_code_pass_evidence",
]
