"""Canonical memory-review BLOCK authentication, RepairDirective gate, and repair spawn.

Authenticates Reviewer BLOCK wake-up notices strictly against canonical task JSON
``memoryReviewState``, enforces non-empty structured ``RepairDirective``s on every open
blocking finding before spawning any repair worker, checks review-round budget and exact
memory tree SHAs, writes the repair verdict artifact atomically, updates the receipt through
``PipelineSeatStore``, and spawns scoped repair through ``process_control``.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.application.curation_pipeline.config import StopReason
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import CHECKPOINT_FILENAME
from agents_remember.application.task_docs.task_doc_route_review import (
    TaskDocError,
    review_settings_limit,
)
from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.pipeline.formal_routing import (
    FormalRefusalCommitOptions,
    check_formal_preflight_for_receipt,
    commit_and_route_formal_refusal,
    extract_sealed_directives,
)
from agents_remember.cli.pipeline.intake import _contract_path_from_receipt, resolve_verdict_file
from agents_remember.cli.pipeline.memory_pass import (
    acknowledge_memory_pass,
    archived_or_refuse,
    refuse_pipeline_message,
    require_completed_reviewer_sender,
    verify_memory_tree_match,
)
from agents_remember.cli.pipeline.observer_journal import ObserverAttachError
from agents_remember.cli.pipeline.observer_session import (
    ObserverAttachOutcome,
    RepairRoundObserverRequest,
    apply_observer_outcome_to_receipt,
    reconfirm_observer_for_repair_round,
)
from agents_remember.cli.pipeline.process_control import (
    PipelineSpawnOptions,
    pipeline_scratch_dir,
    spawn_pipeline_worker,
)
from agents_remember.cli.pipeline.seat_store import (
    PipelineError,
    PipelineSeatStore,
    SeatIdentityGuard,
    is_guided_pipeline_receipt,
    now_iso,
)
from agents_remember.cli.role_activity import publish_receipt_role_agent
from agents_remember.kernel.atomic_write import atomic_write_text
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.curation_pipeline.contracts import RepairDirective
from agents_remember.models.role_agents import RoleMessageCall
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.document_refs import ResolvedTaskDocument, TaskDocumentTopology
from agents_remember.tasks.route_review import (
    AddedFindingRef,
    MemoryReviewState,
    ReviewFinding,
    ReviewRound,
)
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

REPAIR_VERDICT_SCHEMA = "ar-curation-repair-verdict/v1"
UNSTRUCTURED_REVIEW_DIRECTIVES = StopReason.UNSTRUCTURED_REVIEW_DIRECTIVES.value


@dataclass(frozen=True, slots=True)
class VerifiedBlockTrigger:
    """Authenticated canonical Reviewer BLOCK payload bound to one candidate memory tree."""

    agent_id: str
    sender_id: str
    review_round: int
    next_repair_round: int
    expected_memory_tree: str
    expected_code_tree: str
    verdict_ref: str
    verdict_file_path: Path
    checkpoint_path: Path
    remaining_finding_ids: tuple[str, ...]
    sealed_findings: tuple[dict[str, Any], ...]
    contract: WorktreeContract
    all_sealed_finding_ids: tuple[str, ...] = ()
    verdict_file_sha256: str = ""
    verdict_file_text: str = ""


@dataclass(frozen=True, slots=True)
class _CompletedMessageCtx:
    config: McpRuntimeConfig
    call: RoleMessageCall
    resolved: ResolvedTaskDocument
    recipient_path: Path
    recipient_receipt: dict[str, Any]
    agent_id: str
    sender_id: str


def _check_review_round_budget(
    config: McpRuntimeConfig, mem_state: MemoryReviewState, latest: ReviewRound, agent_id: str
) -> None:
    try:
        settings_limit = review_settings_limit(config.coordination_root)
    except TaskDocError as error:
        refuse_pipeline_message(
            agent_id,
            f"Cannot verify review-round budget: {error}",
            "Repair unreadable agentic settings before triggering memory repair.",
        )
    extra = mem_state.additionalRounds or 0
    task_limit = settings_limit + extra
    if len(mem_state.recordedRounds) != latest.round:
        refuse_pipeline_message(
            agent_id,
            "Canonical memoryReviewState recordedRounds history is incomplete.",
            "Inspect canonical memoryReviewState before triggering repair.",
        )
    if mem_state.pending:
        approved_extra = (
            mem_state.round == latest.round + 1 and extra > 0 and mem_state.round <= task_limit
        )
        if not approved_extra:
            refuse_pipeline_message(
                agent_id,
                f"Canonical memoryReviewState round {mem_state.round} is pending without an "
                "approved extra-round transition; close the pending round first.",
                "Record the active memory review round before waking Curator.",
            )
        return
    if mem_state.round != latest.round:
        refuse_pipeline_message(
            agent_id,
            f"Canonical memoryReviewState round ({mem_state.round}) disagrees with latest "
            f"recorded round ({latest.round}).",
            "Reconcile memoryReviewState before triggering repair.",
        )
    if latest.round >= task_limit:
        refuse_pipeline_message(
            agent_id,
            f"review-budget-exhausted: count={latest.round}, limit={task_limit} "
            f"(settings={settings_limit}, additionalRounds={mem_state.additionalRounds}). "
            "Replacing the Curator seat does not reset canonical memoryReviewState.",
            "Obtain an Architect or developer extra-round approval and record it via "
            "task_doc(begin_review) with reviewKind='memory' before retrying.",
        )


def _parse_finding_directives(raw_dirs: object) -> tuple[RepairDirective, ...] | None:
    if raw_dirs is None or isinstance(raw_dirs, (str, bytes)) or not isinstance(raw_dirs, Sequence):
        return None
    parsed: list[RepairDirective] = []
    for item in raw_dirs:
        if isinstance(item, RepairDirective):
            parsed.append(item)
            continue
        try:
            parsed.append(RepairDirective.model_validate(item))
        except (TypeError, ValueError):
            return None
    return tuple(parsed) if parsed else None


def _extract_sealed_findings(
    mem_state: MemoryReviewState, latest: ReviewRound, agent_id: str
) -> tuple[tuple[str, ...], tuple[dict[str, Any], ...], tuple[str, ...]]:
    remaining = [fid.strip() for fid in (mem_state.remainingFindingIds or ()) if fid.strip()]
    if not remaining:
        refuse_pipeline_message(
            agent_id,
            f"Canonical memory BLOCK on round {latest.round} lists zero actionable "
            "remainingFindingIds; refusing repair.",
            "Record at least one sealed finding ID in canonical memoryReviewState.",
        )
    all_items: list[ReviewFinding | AddedFindingRef] = [
        *(mem_state.baselineFindings or ()),
        *(mem_state.addedFindings or ()),
    ]
    by_id: dict[str, ReviewFinding | AddedFindingRef] = {}
    for item in all_items:
        existing = by_id.get(item.findingId)
        if existing is None or (
            isinstance(item, ReviewFinding)
            and item.directives
            and not (isinstance(existing, ReviewFinding) and existing.directives)
        ):
            by_id[item.findingId] = item
    all_sealed_ids = tuple(
        dict.fromkeys(i.findingId.strip() for i in all_items if i.findingId.strip())
    )
    missing_directives: list[str] = []
    sealed: list[dict[str, Any]] = []
    for fid in remaining:
        item = by_id.get(fid)
        desc = (getattr(item, "description", "") or "").strip() if item is not None else ""
        if not desc:
            refuse_pipeline_message(
                agent_id,
                f"Remaining finding {fid!r} lacks a sealed baseline description in memoryReviewState.",
                "Ensure every remainingFindingId is sealed in baselineFindings.",
            )
        directives = _parse_finding_directives(getattr(item, "directives", None))
        if not directives:
            missing_directives.append(fid)
            continue
        sealed.append(
            {
                "findingId": fid,
                "description": desc,
                "directives": [d.model_dump(mode="json") for d in directives],
            }
        )
    if missing_directives:
        refuse_pipeline_message(
            agent_id,
            f"{UNSTRUCTURED_REVIEW_DIRECTIVES}: Canonical memory BLOCK round {latest.round} "
            f"has blocking finding(s) lacking structured RepairDirectives "
            f"({', '.join(missing_directives)}); refusing to spawn scoped repair.",
            "Record structured RepairDirectives on every open blocking finding via "
            "task_doc(record_review) with reviewKind='memory', or coordinate a hosted Curator "
            "step_up via Manager before retrying.",
        )
    return tuple(remaining), tuple(sealed), all_sealed_ids


def _read_admitted_verdict_markdown(verdict_file: Path, agent_id: str) -> tuple[str, str]:
    try:
        raw_bytes = verdict_file.read_bytes()
        text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        refuse_pipeline_message(
            agent_id,
            f"Cannot read admitted verdict file {verdict_file.name}: {error}",
            "Ensure the verdict Markdown file is readable UTF-8 before waking Curator.",
        )
    if not text.strip():
        refuse_pipeline_message(
            agent_id,
            f"Admitted verdict file {verdict_file.name} is empty; refusing repair.",
            "Write the BLOCK findings to the verdict file before waking Curator.",
        )
    return hashlib.sha256(raw_bytes).hexdigest(), text


def _resolve_block_verdict_and_checkpoint(
    recipient_receipt: Mapping[str, Any], latest: ReviewRound, task_dir: Path, agent_id: str
) -> tuple[WorktreeContract, str, Path, Path]:
    contract_raw = _contract_path_from_receipt(recipient_receipt)
    if contract_raw is None:
        refuse_pipeline_message(
            agent_id,
            "Guided-pipeline Curator receipt lacks a contractPath in pipelineLaunchSpec.",
            "Inspect the Curator receipt before retrying.",
        )
    contract = load_contract(Path(contract_raw))
    verdict_ref = getattr(latest, "verdictRef", None)
    if not isinstance(verdict_ref, str) or not verdict_ref.strip():
        refuse_pipeline_message(
            agent_id,
            "Canonical memoryReviewState BLOCK lacks a usable verdictRef.",
            "Record verdictRef with task_doc(record_review) before waking Curator.",
        )
    verdict_file = resolve_verdict_file(verdict_ref, contract, task_dir)
    if verdict_file is None:
        refuse_pipeline_message(
            agent_id,
            f"Canonical memory BLOCK verdictRef {verdict_ref!r} does not resolve to an existing file.",
            "Publish the BLOCK verdict file at the recorded verdictRef path before waking Curator.",
        )
    outcome = recipient_receipt.get("pipelineOutcome")
    ckpt_raw = outcome.get("checkpointPath") if isinstance(outcome, Mapping) else None
    current_round = int(recipient_receipt.get("repairRound") or 1)
    ckpt_path = (
        Path(ckpt_raw).resolve()
        if isinstance(ckpt_raw, str) and ckpt_raw.strip()
        else (
            pipeline_scratch_dir(
                contract.worktree_group,
                uuid.UUID(str(recipient_receipt["requestId"])),
                current_round,
            )
            / CHECKPOINT_FILENAME
        ).resolve()
    )
    if not ckpt_path.is_file():
        refuse_pipeline_message(
            agent_id,
            f"Post-MQC checkpoint is missing for round {current_round} ({ckpt_path.as_posix()}).",
            "Re-run curation or replace the Curator seat with replacesAgentId.",
        )
    return contract, verdict_ref.strip(), verdict_file.resolve(), ckpt_path


def _resolve_latest_block_doc(
    config: McpRuntimeConfig, recipient_receipt: Mapping[str, Any]
) -> ResolvedTaskDocument | None:
    selection = recipient_receipt.get("selection")
    raw_ref = selection.get("taskDocumentRef") if isinstance(selection, Mapping) else None
    if not isinstance(raw_ref, dict):
        return None
    try:
        resolved = TaskDocumentTopology(Path(config.coordination_root)).resolve(
            TaskDocumentRef.model_validate(raw_ref)
        )
    except Exception:
        return None
    mem_state = resolved.document.memoryReviewState
    if (
        mem_state is not None
        and mem_state.recordedRounds
        and mem_state.recordedRounds[-1].kind == "memory"
        and (mem_state.recordedRounds[-1].verdict or "").strip().lower() == "block"
    ):
        return resolved
    return None


def verify_memory_block_trigger(
    config: McpRuntimeConfig,
    resolved: ResolvedTaskDocument,
    recipient_receipt: Mapping[str, Any],
    *,
    agent_id: str,
    sender_id: str,
) -> VerifiedBlockTrigger:
    """Authenticate canonical BLOCK against memoryReviewState, directives, tree SHA, and budget."""
    mem_state = resolved.document.memoryReviewState
    if mem_state is None or not mem_state.recordedRounds:
        refuse_pipeline_message(
            agent_id,
            "Canonical memoryReviewState has no recorded memory review round.",
            "Record the memory review verdict with task_doc(record_review) before waking Curator.",
        )
    latest = mem_state.recordedRounds[-1]
    if latest.kind != "memory" or (latest.verdict or "").strip().lower() != "block":
        refuse_pipeline_message(
            agent_id,
            f"Latest memory review round {latest.round} is not a canonical BLOCK "
            f"(verdict={latest.verdict!r}).",
            "Record a canonical BLOCK verdict before triggering scoped repair.",
        )
    remaining_ids, sealed_findings, all_sealed_ids = _extract_sealed_findings(
        mem_state, latest, agent_id
    )
    _check_review_round_budget(config, mem_state, latest, agent_id)
    verify_memory_tree_match(recipient_receipt, latest, agent_id, label="BLOCK")
    contract, verdict_ref, verdict_file, ckpt_path = _resolve_block_verdict_and_checkpoint(
        recipient_receipt, latest, resolved.path.parent, agent_id
    )
    verdict_sha256, verdict_text = _read_admitted_verdict_markdown(verdict_file, agent_id)
    outcome = recipient_receipt.get("pipelineOutcome") or {}
    return VerifiedBlockTrigger(
        agent_id=agent_id,
        sender_id=sender_id,
        review_round=latest.round,
        next_repair_round=int(recipient_receipt.get("repairRound") or 1) + 1,
        expected_memory_tree=str(outcome.get("memoryTree") or ""),
        expected_code_tree=str(outcome.get("codeTree") or ""),
        verdict_ref=verdict_ref,
        verdict_file_path=verdict_file,
        checkpoint_path=ckpt_path,
        remaining_finding_ids=remaining_ids,
        sealed_findings=sealed_findings,
        contract=contract,
        all_sealed_finding_ids=all_sealed_ids,
        verdict_file_sha256=verdict_sha256,
        verdict_file_text=verdict_text,
    )


def _write_repair_verdict_artifact(
    receipt: Mapping[str, Any],
    trigger: VerifiedBlockTrigger,
    call: RoleMessageCall,
    triggered_at: str,
) -> tuple[Path, str]:
    round_dir = pipeline_scratch_dir(
        trigger.contract.worktree_group,
        uuid.UUID(str(receipt["requestId"])),
        trigger.next_repair_round,
    )
    verdict_path = (
        round_dir / f"repair_verdict-r{trigger.review_round}-{uuid.uuid4().hex[:8]}.json"
    ).resolve()
    if verdict_path.exists():
        raise FileExistsError(verdict_path.as_posix())
    payload = {
        "schema": REPAIR_VERDICT_SCHEMA,
        "reviewRound": trigger.review_round,
        "repairRound": trigger.next_repair_round,
        "expectedMemoryTree": trigger.expected_memory_tree,
        "expectedCodeTree": trigger.expected_code_tree,
        "checkpointPath": trigger.checkpoint_path.as_posix(),
        "verdictRef": trigger.verdict_ref,
        "verdictFilePath": trigger.verdict_file_path.as_posix(),
        "verdictFileSha256": trigger.verdict_file_sha256,
        "verdictFileText": trigger.verdict_file_text,
        "remainingFindingIds": list(trigger.remaining_finding_ids),
        "allSealedFindingIds": list(trigger.all_sealed_finding_ids),
        "sealedFindings": list(trigger.sealed_findings),
        "triggeredBy": trigger.sender_id,
        "triggeredAt": triggered_at,
        "triggerMessageText": call.text,
    }
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    atomic_write_text(verdict_path, text, mode=0o600)
    return verdict_path, hashlib.sha256(text.encode("utf-8")).hexdigest()


def _admit_repair_transition(
    msg: _CompletedMessageCtx,
    trigger: VerifiedBlockTrigger,
    observer_outcome: ObserverAttachOutcome | None,
) -> tuple[dict[str, Any], Path, str]:
    sig = {
        "reviewRound": trigger.review_round,
        "memoryTree": trigger.expected_memory_tree,
        "remainingFindingIds": sorted(trigger.remaining_finding_ids),
    }
    guard = SeatIdentityGuard.from_receipt(msg.recipient_receipt, expected_statuses=("completed",))
    published_path: list[Path] = []
    now = now_iso()

    def _admit(current: dict[str, Any]) -> dict[str, Any]:
        handled = list(current.get("repairTriggersHandled") or ())
        if sig in handled:
            refuse_pipeline_message(
                msg.agent_id,
                f"Memory BLOCK round {trigger.review_round} for tree "
                f"{trigger.expected_memory_tree} was already triggered on this Curator seat "
                "(replay refused).",
                "Wait for the repair candidate or record a new memory review round.",
            )
        try:
            verdict_json_path, verdict_sha256 = _write_repair_verdict_artifact(
                current, trigger, msg.call, now
            )
        except FileExistsError:
            refuse_pipeline_message(
                msg.agent_id,
                f"Immutable repair verdict for round {trigger.next_repair_round} already exists "
                "(replay or racing wake refused).",
                "Inspect the leaf's current Curator receipt before retrying.",
            )
        published_path.append(verdict_json_path)
        updated = {
            **current,
            "repairTriggersHandled": [*handled, sig],
            "expectedMemoryTree": trigger.expected_memory_tree,
            "repairRound": trigger.next_repair_round,
            "repairVerdictPath": verdict_json_path.as_posix(),
            "repairVerdictSha256": verdict_sha256,
            "status": "starting",
            "startingAt": now,
            "updatedAt": now,
            "detail": (
                f"Starting scoped Reviewer repair (round {trigger.next_repair_round}, "
                f"findings={', '.join(trigger.remaining_finding_ids)})."
            ),
        }
        updated.pop("pipelineProcess", None)
        updated.pop("terminalObservedAt", None)
        if observer_outcome is not None:
            apply_observer_outcome_to_receipt(updated, observer_outcome)
        return updated

    tx = PipelineSeatStore.transition(msg.recipient_path, guard, _admit, touch_updated_at=False)
    if not tx.committed or tx.receipt is None or not published_path:
        archived_or_refuse(
            tx.reason,
            msg.agent_id,
            f"Guided-pipeline Curator {msg.agent_id} changed, closed, or retired before "
            "repair could start.",
        )
    publish_receipt_role_agent(msg.config, tx.receipt)
    return tx.receipt, published_path[0], str(tx.receipt.get("pipelineProfile") or "unknown")


def handle_pipeline_block_message(msg: _CompletedMessageCtx) -> dict[str, Any]:
    """Authenticate a canonical Reviewer BLOCK and spawn scoped repair on the same Curator seat."""
    trigger = verify_memory_block_trigger(
        msg.config,
        msg.resolved,
        msg.recipient_receipt,
        agent_id=msg.agent_id,
        sender_id=msg.sender_id,
    )
    preflight = check_formal_preflight_for_receipt(
        msg.config,
        msg.recipient_receipt,
        contract=trigger.contract,
        repair_directives=extract_sealed_directives(trigger.sealed_findings),
    )
    if preflight.refuse:
        commit_and_route_formal_refusal(
            msg.config,
            msg.recipient_path,
            msg.recipient_receipt,
            preflight,
            options=FormalRefusalCommitOptions(expected_statuses=("completed",)),
        )
        refuse_pipeline_message(msg.agent_id, preflight.detail, preflight.next_action)
    try:
        observer_outcome = reconfirm_observer_for_repair_round(
            msg.config,
            msg.recipient_path,
            msg.recipient_receipt,
            RepairRoundObserverRequest(
                review_round=trigger.review_round,
                next_repair_round=trigger.next_repair_round,
                findings=tuple(trigger.remaining_finding_ids),
                sender_id=msg.sender_id,
            ),
        )
    except ObserverAttachError as error:
        refuse_pipeline_message(
            msg.agent_id,
            f"Could not re-confirm foreground Curator observer before repair round "
            f"{trigger.next_repair_round}: {error}",
            "Restore Paseo / observer availability and retry the same BLOCK message.",
            refusal="host-unreachable",
        )
    admitted, verdict_json_path, profile_name = _admit_repair_transition(
        msg, trigger, observer_outcome
    )
    spawn = spawn_pipeline_worker(
        msg.config,
        msg.recipient_path,
        admitted,
        PipelineSpawnOptions(
            mode="repair",
            repair_verdict_path=verdict_json_path,
            detail=(
                f"Guided curation pipeline repairing round {trigger.next_repair_round} "
                f"({profile_name}, findings={', '.join(trigger.remaining_finding_ids)})."
            ),
        ),
    )
    if not spawn.ok:
        refuse_pipeline_message(
            msg.agent_id,
            f"spawn_failed: Failed to start guided-pipeline scoped repair worker: {spawn.error}",
            "Inspect the Curator receipt or replace the seat with replacesAgentId.",
        )
    return {
        "ok": True,
        "status": "accepted",
        "recipientAgentId": msg.agent_id,
        "taken": "started",
        "detail": (
            f"Guided-pipeline Curator authenticated canonical memory BLOCK "
            f"(round {trigger.review_round}, findings={', '.join(trigger.remaining_finding_ids)}) "
            f"and started scoped repair round {trigger.next_repair_round}."
        ),
    }


def handle_pipeline_completed_message(
    config: McpRuntimeConfig,
    call: RoleMessageCall,
    sender: StartingAgent | None,
    recipient_path: Path,
    recipient_receipt: dict[str, Any],
) -> dict[str, Any]:
    """Dispatch canonical Reviewer BLOCK or PASS notices addressed to a completed pipeline seat."""
    if not is_guided_pipeline_receipt(recipient_receipt):
        raise PipelineError("handle_pipeline_completed_message requires a guided-pipeline receipt")
    block_resolved = _resolve_latest_block_doc(config, recipient_receipt)
    if block_resolved is not None:
        agent_id, sender_id, _task_ref = require_completed_reviewer_sender(
            config, sender, recipient_receipt
        )
        return handle_pipeline_block_message(
            _CompletedMessageCtx(
                config, call, block_resolved, recipient_path, recipient_receipt, agent_id, sender_id
            )
        )
    return acknowledge_memory_pass(config, call, sender, recipient_path, recipient_receipt)


__all__ = [
    "REPAIR_VERDICT_SCHEMA",
    "UNSTRUCTURED_REVIEW_DIRECTIVES",
    "VerifiedBlockTrigger",
    "handle_pipeline_block_message",
    "handle_pipeline_completed_message",
    "verify_memory_block_trigger",
]
