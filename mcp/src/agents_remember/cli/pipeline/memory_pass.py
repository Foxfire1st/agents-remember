"""Canonical memory-review PASS verification, acknowledgement, and shared tree/sender checks.

Authenticates Reviewer memory PASS verdicts exclusively from canonical
``TaskDocument.memoryReviewState`` (zero verdict Markdown parsing), verifies exact candidate
and live memory tree SHAs, commits ``passAcknowledged`` through ``PipelineSeatStore``, and
appends the acknowledgement section atomically to the canonical summary report.
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NoReturn

from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.pipeline.intake import (
    _contract_path_from_receipt,
    _receipt_holder_id,
    live_leaf_seat_receipt,
    resolve_verdict_file,
)
from agents_remember.cli.pipeline.observer_journal import emit_journal_event_for_receipt
from agents_remember.cli.pipeline.seat_store import PipelineSeatStore, SeatIdentityGuard, now_iso
from agents_remember.kernel.atomic_write import atomic_write_text
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.role_agents import RoleMessageCall
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.document_refs import TaskDocumentTopology
from agents_remember.tasks.route_review import PASSING_VERDICTS, ReviewRound, usable_verdict_ref
from agents_remember.worktrees.modules.git import worktree_candidate_tree
from agents_remember.worktrees.worktree_contract import load_contract


def refuse_pipeline_message(
    agent_id: str,
    detail: str,
    next_action: str,
    *,
    refusal: str = "scope-check-failed",
) -> NoReturn:
    """Raise a canonical role-message refusal bound to ``agent_id``."""
    from agents_remember.cli.role_message_delivery import _Refused  # noqa: PLC0415

    raise _Refused(refusal, detail, next_action, recipientAgentId=agent_id)


def archived_or_refuse(reason: str, agent_id: str, detail: str) -> NoReturn:
    """Raise archived when the receipt disappeared, otherwise raise a scope refusal."""
    from agents_remember.cli.paseo_role_recipients import _archived  # noqa: PLC0415

    if reason == "missing":
        raise _archived(agent_id)
    refuse_pipeline_message(
        agent_id, detail, "Inspect the leaf's current Curator receipt before retrying."
    )


def require_completed_reviewer_sender(
    config: McpRuntimeConfig, sender: StartingAgent | None, recipient_receipt: dict[str, Any]
) -> tuple[str, str, TaskDocumentRef]:
    """Require a completed Curator seat addressed by the leaf's current live Reviewer."""
    status = str(recipient_receipt.get("status") or "")
    agent_id = str(recipient_receipt.get("agentId") or "")
    if status != "completed":
        refuse_pipeline_message(
            agent_id,
            f"Guided-pipeline Curator {agent_id} is {status!r} and does not accept free-text messages.",
            "Wait for completion or inspect the canonical summary report via Result.",
            refusal="recipient-busy" if status in {"starting", "running"} else "scope-check-failed",
        )
    selection = recipient_receipt.get("selection")
    if not isinstance(selection, Mapping) or not isinstance(selection.get("taskDocumentRef"), dict):
        refuse_pipeline_message(
            agent_id,
            "Guided-pipeline Curator receipt lacks a leaf taskDocumentRef.",
            "Inspect the receipt before retrying.",
        )
    reviewer_pair = live_leaf_seat_receipt(config, selection, "reviewer")
    reviewer_id = _receipt_holder_id(reviewer_pair[1]) if reviewer_pair else None
    sender_id = sender.agent_id if sender is not None else None
    if reviewer_id is None or sender_id != reviewer_id:
        refuse_pipeline_message(
            agent_id,
            "Only the leaf's current live Reviewer may deliver a canonical memory PASS or BLOCK "
            "verdict notice to a completed guided-pipeline Curator.",
            "Have the leaf Reviewer record canonical memoryReviewState and send the verdict notice.",
        )
    return agent_id, sender_id, TaskDocumentRef.model_validate(selection["taskDocumentRef"])


def live_memory_tree_for_receipt(receipt: Mapping[str, Any]) -> str | None:
    """Compute the live Git candidate tree SHA of the leaf memory worktree."""
    contract_path = _contract_path_from_receipt(receipt)
    if contract_path is None:
        return None
    try:
        contract = load_contract(Path(contract_path))
        if contract.memory_worktree is None or not contract.memory_worktree.is_dir():
            return None
        with TemporaryDirectory(prefix="ar-mem-pass-tree-") as tmp:
            return worktree_candidate_tree(contract.memory_worktree, Path(tmp) / "idx")
    except Exception:
        return None


def verify_memory_tree_match(
    recipient_receipt: Mapping[str, Any], latest: ReviewRound, agent_id: str, *, label: str = "PASS"
) -> None:
    """Verify reviewed ``memoryTree`` equals both the candidate receipt tree and live worktree."""
    outcome = recipient_receipt.get("pipelineOutcome")
    expected_tree = outcome.get("memoryTree") if isinstance(outcome, Mapping) else None
    if not expected_tree or expected_tree == "unreadable" or latest.memoryTree != expected_tree:
        refuse_pipeline_message(
            agent_id,
            f"Canonical memoryReviewState tree ({latest.memoryTree!r}) does not match the "
            f"Curator candidate memory tree ({expected_tree!r}); stale {label} refused.",
            "Record memory review against the exact candidate memory tree SHA.",
        )
    live_tree = live_memory_tree_for_receipt(recipient_receipt)
    if not live_tree or live_tree != expected_tree:
        refuse_pipeline_message(
            agent_id,
            f"Live memory worktree ({live_tree!r}) could not be verified equal to the reviewed "
            f"candidate tree ({expected_tree!r}); {label} refused.",
            "Ensure the leaf memory worktree is readable and matches the reviewed candidate tree.",
        )


def append_pass_acknowledgement_to_report(receipt: Mapping[str, Any]) -> None:
    """Atomically append the verified memory PASS acknowledgement block to the canonical report."""
    report = receipt.get("report")
    canonical = report.get("canonicalPath") if isinstance(report, Mapping) else None
    ack = receipt.get("passAcknowledged")
    if not isinstance(canonical, str) or not isinstance(ack, Mapping):
        return
    path = Path(canonical)
    if not path.is_file():
        return
    section = (
        "\n\n## Memory Review PASS Acknowledged\n\n"
        f"- Round: `{ack['round']}`\n"
        f"- Verdict: `{ack['verdict']}`\n"
        f"- Candidate memory tree: `{ack['memoryTree']}`\n"
        f"- Verdict ref: `{ack.get('verdictRef') or 'none'}`\n"
        f"- Verified by Reviewer: `{ack['by']}` at `{ack['at']}`\n"
        "- Note: Reviewer retains sole authority to report `closeout-ready` after Final checks.\n"
    )
    with contextlib.suppress(OSError):
        atomic_write_text(path, path.read_text(encoding="utf-8") + section)


def verify_memory_pass_round(
    config: McpRuntimeConfig, sender: StartingAgent | None, recipient_receipt: dict[str, Any]
) -> tuple[str, str, ReviewRound, str]:
    """Verify canonical ``memoryReviewState`` clean PASS and exact candidate memory tree."""
    agent_id, sender_id, task_ref = require_completed_reviewer_sender(
        config, sender, recipient_receipt
    )
    resolved = TaskDocumentTopology(Path(config.coordination_root)).resolve(task_ref)
    mem_state = resolved.document.memoryReviewState
    if mem_state is None or not mem_state.recordedRounds:
        refuse_pipeline_message(
            agent_id,
            "Canonical memoryReviewState has no recorded memory review round.",
            "Record the memory review verdict with task_doc(record_review) before notifying Curator.",
        )
    if mem_state.pending or mem_state.remainingFindingIds:
        refuse_pipeline_message(
            agent_id,
            "Canonical memoryReviewState is pending or still has open findings; cannot acknowledge PASS.",
            "Close the active memory review round before sending a PASS notice.",
        )
    latest = mem_state.recordedRounds[-1]
    verdict = (latest.verdict or "").strip().lower()
    if latest.kind != "memory" or verdict not in PASSING_VERDICTS:
        refuse_pipeline_message(
            agent_id,
            f"Latest memory review round {latest.round} is not a clean PASS "
            f"(verdict={latest.verdict!r}); "
            "free-text messages are refused on this seat.",
            "Record a canonical PASS, pass-with-notes, or BLOCK memory review round.",
        )
    verdict_ref = usable_verdict_ref(latest.verdictRef)
    if verdict_ref is None:
        refuse_pipeline_message(
            agent_id,
            "Canonical memoryReviewState lacks a usable verdictRef.",
            "Record verdictRef with task_doc(record_review) before notifying Curator.",
        )
    contract_raw = _contract_path_from_receipt(recipient_receipt)
    if (
        contract_raw
        and resolve_verdict_file(
            verdict_ref, load_contract(Path(contract_raw)), resolved.path.parent
        )
        is None
    ):
        refuse_pipeline_message(
            agent_id,
            f"Canonical memoryReviewState verdictRef {verdict_ref!r} does not resolve to an existing file.",
            "Publish the memory review verdict file before notifying Curator.",
        )
    verify_memory_tree_match(recipient_receipt, latest, agent_id, label="PASS")
    return agent_id, sender_id, latest, verdict


def acknowledge_memory_pass(
    config: McpRuntimeConfig,
    call: RoleMessageCall,
    sender: StartingAgent | None,
    recipient_path: Path,
    recipient_receipt: dict[str, Any],
) -> dict[str, Any]:
    """Authenticate and record a canonical memory-review PASS notice on a completed Curator."""
    agent_id, sender_id, latest, verdict = verify_memory_pass_round(
        config, sender, recipient_receipt
    )
    guard = SeatIdentityGuard.from_receipt(
        recipient_receipt, expected_statuses=("completed",), allow_retire_intent=True
    )

    def _record_pass(current: dict[str, Any]) -> dict[str, Any]:
        prior_ack = current.get("passAcknowledged")
        if (
            isinstance(prior_ack, Mapping)
            and prior_ack.get("round") == latest.round
            and prior_ack.get("memoryTree") == latest.memoryTree
        ):
            refuse_pipeline_message(
                agent_id,
                f"Memory PASS round {latest.round} for tree {latest.memoryTree} was already "
                "acknowledged on this guided-pipeline Curator seat.",
                "Reviewer owns closeout-ready reporting after Final checks.",
            )
        now = now_iso()
        return {
            **current,
            "passAcknowledged": {
                "round": latest.round,
                "verdict": verdict,
                "memoryTree": latest.memoryTree,
                "verdictRef": latest.verdictRef,
                "by": sender_id,
                "at": now,
                "text": call.text,
            },
            "updatedAt": now,
        }

    tx = PipelineSeatStore.transition(recipient_path, guard, _record_pass, touch_updated_at=False)
    if not tx.committed or tx.receipt is None:
        archived_or_refuse(
            tx.reason,
            agent_id,
            f"Guided-pipeline Curator {agent_id} changed, closed, or retired before PASS "
            "acknowledgement could be recorded.",
        )
    append_pass_acknowledgement_to_report(tx.receipt)
    emit_journal_event_for_receipt(
        tx.receipt,
        "message_received",
        senderRole="reviewer",
        senderAgentId=sender_id,
        verdict=verdict,
        reviewRound=latest.round,
        memoryTree=latest.memoryTree,
        detail=f"Reviewer memory {verdict} acknowledged (round {latest.round}).",
    )
    return {
        "ok": True,
        "status": "accepted",
        "recipientAgentId": agent_id,
        "detail": (
            f"Guided-pipeline Curator acknowledged canonical memory {verdict} "
            f"(round {latest.round}, tree {latest.memoryTree}). Reviewer owns closeout-ready reporting."
        ),
        "taken": "acknowledged-pass",
    }


__all__ = [
    "acknowledge_memory_pass",
    "append_pass_acknowledgement_to_report",
    "archived_or_refuse",
    "live_memory_tree_for_receipt",
    "refuse_pipeline_message",
    "require_completed_reviewer_sender",
    "verify_memory_pass_round",
    "verify_memory_tree_match",
]
