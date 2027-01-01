"""CLI routing and single-writer receipt settlement for formal-verification preflight refusals.

Keeps ``cli/pipeline/intake.py``, ``curate_execution.py``, and ``repair.py`` thin while committing
all terminal refusal receipts strictly through ``PipelineSeatStore`` and draining Manager/Reviewer
full-capability Curator step-up notices through ``cli/pipeline/delivery_intents.py``.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from agents_remember.application.curation_pipeline.config import HarnessAbort
from agents_remember.application.curation_pipeline.formal_preflight import (
    FORMAL_VERIFICATION_REQUIRED,
    FormalPreflightResult,
    evaluate_formal_preflight,
)
from agents_remember.application.curation_pipeline.repair.scoped_repair import (
    RepairVerdictSpec,
    load_verified_repair_verdict,
)
from agents_remember.cli.pipeline.delivery_ledger import (
    FailureIntentSpec,
    attach_terminal_failure_intents,
)
from agents_remember.cli.pipeline.observer_journal import emit_journal_event_for_receipt
from agents_remember.cli.pipeline.seat_store import (
    PipelineExecutionError,
    PipelineSeatStore,
    SeatIdentityGuard,
    now_iso,
)
from agents_remember.cli.role_activity import unpublish_receipt_role_agent
from agents_remember.cli.role_launch_receipts import _receipt_path
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.role_launcher import RoleSelection
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.document import TaskDocument
from agents_remember.tasks.document_refs import TaskDocumentTopology
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

if TYPE_CHECKING:
    from agents_remember.cli.role_held_messages import _DrainBatch

__all__ = [
    "FormalRefusalCommitOptions",
    "check_formal_preflight_for_receipt",
    "check_formal_preflight_for_task",
    "commit_and_route_formal_refusal",
    "directives_from_repair_verdict",
    "directives_from_verdict_spec",
    "extract_sealed_directives",
    "held_preflight_refusal",
    "load_and_verify_bound_repair_verdict",
    "refuse_held_open_if_formal",
    "require_no_formal_surface_for_task",
]


@dataclass(frozen=True, slots=True)
class FormalRefusalCommitOptions:
    """Commit policy for settling a guided-pipeline seat on formal preflight refusal."""

    expected_statuses: tuple[str, ...] = ("held", "starting", "completed")
    mark_reviewer_checked: bool = False


def extract_sealed_directives(sealed_findings: Sequence[Mapping[str, Any]]) -> tuple[Any, ...]:
    """Flatten typed ``RepairDirective`` entries across sealed blocking findings."""
    collected: list[Any] = []
    for finding in sealed_findings:
        raw = finding.get("directives")
        if isinstance(raw, (list, tuple)):
            collected.extend(raw)
    return tuple(collected)


def directives_from_verdict_spec(spec: RepairVerdictSpec | None) -> tuple[Any, ...]:
    """Flatten typed ``RepairDirective`` entries from an already-verified ``RepairVerdictSpec``."""
    if spec is None:
        return ()
    return tuple(d for finding in spec.sealed_findings for d in (finding.directives or ()))


def load_and_verify_bound_repair_verdict(
    receipt: Mapping[str, Any], repair_verdict_path: Path | None
) -> RepairVerdictSpec | None:
    """Read, SHA-verify, parse, and receipt-bind ``repair_verdict.json`` once before preflight."""
    if repair_verdict_path is None:
        return None
    expected_sha = str(receipt.get("repairVerdictSha256") or "").strip()
    if not expected_sha:
        raise PipelineExecutionError("Repair receipt lacks repairVerdictSha256.")
    try:
        spec = load_verified_repair_verdict(repair_verdict_path, expected_sha)
    except HarnessAbort as err:
        raise PipelineExecutionError(f"Repair verdict verification failed: {err.detail}") from err
    launch = receipt.get("pipelineLaunchSpec")
    launch_map = launch if isinstance(launch, Mapping) else {}
    exp_round = receipt.get("repairRound")
    if type(exp_round) is not int or spec.repair_round != exp_round:
        raise PipelineExecutionError(
            f"Repair verdict repairRound {spec.repair_round!r} does not match receipt {exp_round!r}."
        )
    exp_leaf = str(launch_map.get("leafId") or "").strip()
    if not exp_leaf or spec.leaf_id != exp_leaf:
        raise PipelineExecutionError(f"Repair verdict leafId {spec.leaf_id!r} mismatch.")
    exp_contract = str(launch_map.get("contractPath") or "").strip()
    if not exp_contract or Path(spec.contract_path).resolve() != Path(exp_contract).resolve():
        raise PipelineExecutionError("Repair verdict contractPath does not match receipt.")
    req_id = str(receipt.get("requestId") or "").strip()
    ag_id = str(receipt.get("agentId") or "").strip()
    if req_id and ag_id and (spec.receipt_request_id != req_id or spec.receipt_agent_id != ag_id):
        raise PipelineExecutionError("Repair verdict receipt identity does not match receipt.")
    return spec


def directives_from_repair_verdict(repair_verdict_path: Path | None) -> tuple[Any, ...]:
    """Read sealed finding directives from an immutable ``repair_verdict-*.json`` artifact."""
    if repair_verdict_path is None or not repair_verdict_path.is_file():
        return ()
    try:
        data = json.loads(repair_verdict_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    sealed = data.get("sealedFindings") if isinstance(data, Mapping) else None
    if not isinstance(sealed, list):
        return ()
    return extract_sealed_directives([f for f in sealed if isinstance(f, Mapping)])


def _task_doc_from_receipt(
    config: McpRuntimeConfig, receipt: Mapping[str, Any]
) -> TaskDocument | None:
    selection = receipt.get("selection")
    raw_ref = selection.get("taskDocumentRef") if isinstance(selection, Mapping) else None
    if not isinstance(raw_ref, dict):
        return None
    try:
        resolved = TaskDocumentTopology(Path(config.coordination_root)).resolve(
            TaskDocumentRef.model_validate(raw_ref)
        )
    except Exception:
        return None
    return resolved.document


def _contract_from_receipt(receipt: Mapping[str, Any]) -> WorktreeContract | None:
    spec = receipt.get("pipelineLaunchSpec")
    raw = spec.get("contractPath") if isinstance(spec, Mapping) else None
    if not isinstance(raw, str) or not raw.strip():
        ws = receipt.get("workspace")
        raw = ws.get("contractPath") if isinstance(ws, Mapping) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return load_contract(Path(raw))
    except Exception:
        return None


def check_formal_preflight_for_task(
    task_document: TaskDocument, contract: WorktreeContract
) -> FormalPreflightResult:
    """Run deterministic read-only formal preflight for a resolved leaf task and contract."""
    return evaluate_formal_preflight(contract, task_document=task_document)


def check_formal_preflight_for_receipt(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    *,
    contract: WorktreeContract | None = None,
    repair_directives: Sequence[Any] = (),
) -> FormalPreflightResult:
    """Run deterministic read-only formal preflight for a guided-pipeline Curator receipt."""
    resolved_contract = contract or _contract_from_receipt(receipt)
    if resolved_contract is None:
        return FormalPreflightResult(refuse=False, triggers=(), detail="", next_action="")
    return evaluate_formal_preflight(
        resolved_contract,
        task_document=_task_doc_from_receipt(config, receipt),
        repair_directives=repair_directives,
    )


def commit_and_route_formal_refusal(
    config: McpRuntimeConfig,
    receipt_path: Path,
    expected_receipt: Mapping[str, Any],
    preflight: FormalPreflightResult,
    *,
    options: FormalRefusalCommitOptions | None = None,
) -> dict[str, Any] | None:
    """Commit formal preflight refusal via ``PipelineSeatStore`` and drain delivery intents."""
    from agents_remember.cli.pipeline.delivery_intents import (  # noqa: PLC0415
        drain_pipeline_delivery_intents,
    )
    from agents_remember.cli.pipeline.recovery_index import (  # noqa: PLC0415
        receipt_needs_recovery,
        register_pipeline_recovery_path,
    )

    opts = options or FormalRefusalCommitOptions()
    guard = SeatIdentityGuard.from_receipt(
        expected_receipt,
        expected_statuses=opts.expected_statuses,
        check_repair_round=True,
        require_no_process=(opts.expected_statuses == ("held",)),
    )

    def _refuse(current: dict[str, Any]) -> dict[str, Any]:
        now = now_iso()
        if opts.mark_reviewer_checked and not current.get("intakeMode"):
            current["intakeMode"] = "reviewer-checked"
        outcome = {
            "status": "failed",
            "stopReason": FORMAL_VERIFICATION_REQUIRED,
            "internalReason": FORMAL_VERIFICATION_REQUIRED,
            "lastStage": "preflight",
            "detail": preflight.detail,
            "computationOk": False,
            "evidenceFlushed": True,
            "innerSeatsArchived": True,
            "handoffDelivered": False,
            "pendingDelivery": None,
        }
        current.update(
            status="failed",
            heldSeat=False,
            stopReason=FORMAL_VERIFICATION_REQUIRED,
            detail=preflight.detail,
            updatedAt=now,
            terminalObservedAt=now,
            pipelineOutcome=outcome,
        )
        spec = FailureIntentSpec(
            stop_reason=FORMAL_VERIFICATION_REQUIRED,
            internal_reason=FORMAL_VERIFICATION_REQUIRED,
            last_stage="preflight",
            detail=preflight.detail,
        )
        attach_terminal_failure_intents(current, spec)
        return current

    tx = PipelineSeatStore.transition(receipt_path, guard, _refuse, touch_updated_at=False)
    if not tx.committed or tx.receipt is None:
        return None
    committed = tx.receipt
    unpublish_receipt_role_agent(config, str(committed.get("agentId") or ""))
    emit_journal_event_for_receipt(
        committed,
        "run_terminal",
        status="failed",
        stopReason=FORMAL_VERIFICATION_REQUIRED,
        internalReason=FORMAL_VERIFICATION_REQUIRED,
        detail=preflight.detail,
    )
    if receipt_needs_recovery(committed):
        register_pipeline_recovery_path(config.coordination_root, receipt_path, committed)
    with contextlib.suppress(Exception):
        return drain_pipeline_delivery_intents(config, receipt_path, expected_receipt=committed)
    return committed


def require_no_formal_surface_for_task(
    task_document: TaskDocument, contract: WorktreeContract
) -> None:
    """Raise ``HTTPException(409)`` when direct guided-pipeline launch hits a formal trigger."""
    preflight = check_formal_preflight_for_task(task_document, contract)
    if preflight.refuse:
        raise HTTPException(
            status_code=409,
            detail=f"{preflight.detail} {preflight.next_action}",
        )


def held_preflight_refusal(
    config: McpRuntimeConfig,
    recipient_receipt: Mapping[str, Any],
    agent_id: str,
) -> dict[str, Any] | None:
    """Refuse held-seat wake read-only on formal leaves and route Manager step-up notice."""
    preflight = check_formal_preflight_for_receipt(config, recipient_receipt)
    if not preflight.refuse:
        return None
    selection = recipient_receipt.get("selection")
    if isinstance(selection, Mapping):
        with contextlib.suppress(Exception):
            rpath = _receipt_path(config, RoleSelection.model_validate(selection))
            if rpath.is_file():
                commit_and_route_formal_refusal(
                    config,
                    rpath,
                    recipient_receipt,
                    preflight,
                    options=FormalRefusalCommitOptions(expected_statuses=("held",)),
                )
    return {
        "ok": False,
        "status": "refused",
        "refusal": "scope-check-failed",
        "recipientAgentId": agent_id,
        "detail": preflight.detail,
        "nextAction": preflight.next_action,
    }


def refuse_held_open_if_formal(batch: _DrainBatch) -> dict[str, Any] | None:
    """Refuse held-seat drain/open read-only on formal leaves and route step-up notices."""
    preflight = check_formal_preflight_for_receipt(batch.config, batch.receipt)
    if not preflight.refuse:
        return None
    commit_and_route_formal_refusal(
        batch.config,
        batch.path,
        batch.receipt,
        preflight,
        options=FormalRefusalCommitOptions(expected_statuses=("held",), mark_reviewer_checked=True),
    )
    return {
        "outcome": "cannot-open",
        "detail": f"{preflight.detail} {preflight.next_action}",
    }
