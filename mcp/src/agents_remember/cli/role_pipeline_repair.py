"""Canonical sealed-verdict BLOCK authentication and detached repair spawn for pipeline Curators.

Authenticates Reviewer BLOCK wake-up messages strictly against canonical task JSON
``memoryReviewState``, AR's existing review-round budget (``orchestration.loops.defaults.maxRounds``
plus ``additionalRounds``, never hardcoded), exact candidate and live memory tree SHAs, and
non-empty sealed ``remainingFindingIds``. Spawns ``_curate-execution --receipt <path>
--repair-verdict <verdict_path>`` using the same ``starting -> PID publication -> running ->
positive release byte`` protocol as initial execution.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from agents_remember.application.curation_pipeline.post_mqc_checkpoint import CHECKPOINT_FILENAME
from agents_remember.application.task_docs.task_doc_route_review import (
    TaskDocError,
    review_settings_limit,
)
from agents_remember.cli.role_activity import publish_receipt_role_agent
from agents_remember.cli.role_pipeline_seat import (
    apply_observed_pipeline_choices,
    is_guided_pipeline_receipt,
    pipeline_scratch_dir,
    spawn_pipeline_execution,
)
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.role_agents import RoleMessageCall
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.document_refs import TaskDocumentTopology
from agents_remember.worktrees.modules.git import worktree_candidate_tree
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

REPAIR_VERDICT_SCHEMA = "ar-curation-repair-verdict/v1"
REPAIR_VERDICT_FILENAME = "repair_verdict.json"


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


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _check_review_round_budget(
    config: McpRuntimeConfig,
    mem_state: Any,
    latest: Any,
    agent_id: str,
) -> None:
    from agents_remember.cli.role_message_delivery import _Refused  # noqa: PLC0415

    try:
        settings_limit = review_settings_limit(config.coordination_root)
    except TaskDocError as error:
        raise _Refused(
            "scope-check-failed",
            f"Cannot verify review-round budget: {error}",
            "Repair unreadable agentic settings before triggering memory repair.",
            recipientAgentId=agent_id,
        ) from error
    task_limit = settings_limit + int(getattr(mem_state, "additionalRounds", 0) or 0)
    completed_rounds = len(mem_state.recordedRounds)
    if completed_rounds != latest.round:
        raise _Refused(
            "scope-check-failed",
            "Canonical memoryReviewState recordedRounds history is incomplete.",
            "Inspect canonical memoryReviewState before triggering repair.",
            recipientAgentId=agent_id,
        )
    if mem_state.pending:
        approved_extra = (
            mem_state.round == latest.round + 1
            and int(getattr(mem_state, "additionalRounds", 0) or 0) > 0
            and mem_state.round <= task_limit
        )
        if not approved_extra:
            raise _Refused(
                "scope-check-failed",
                f"Canonical memoryReviewState round {mem_state.round} is pending without an "
                "approved extra-round transition; close the pending round first.",
                "Record the active memory review round before waking Curator.",
                recipientAgentId=agent_id,
            )
        return
    if mem_state.round != latest.round:
        raise _Refused(
            "scope-check-failed",
            f"Canonical memoryReviewState round ({mem_state.round}) disagrees with latest "
            f"recorded round ({latest.round}).",
            "Reconcile memoryReviewState before triggering repair.",
            recipientAgentId=agent_id,
        )
    if latest.round >= task_limit:
        raise _Refused(
            "scope-check-failed",
            f"review-budget-exhausted: count={latest.round}, limit={task_limit} "
            f"(settings={settings_limit}, additionalRounds={mem_state.additionalRounds}). "
            "Replacing the Curator seat does not reset canonical memoryReviewState.",
            "Obtain an Architect or developer extra-round approval and record it via "
            "task_doc(begin_review) with reviewKind='memory' before retrying.",
            recipientAgentId=agent_id,
        )


def _extract_sealed_findings(
    mem_state: Any, latest: Any, agent_id: str
) -> tuple[tuple[str, ...], tuple[dict[str, Any], ...], tuple[str, ...]]:
    from agents_remember.cli.role_message_delivery import _Refused  # noqa: PLC0415

    remaining = [
        str(fid).strip() for fid in (mem_state.remainingFindingIds or ()) if str(fid).strip()
    ]
    if latest.findingsRemain is not True or not remaining:
        raise _Refused(
            "scope-check-failed",
            f"Canonical memory BLOCK on round {latest.round} lists zero actionable "
            "remainingFindingIds; refusing repair.",
            "Record at least one sealed finding ID in canonical memoryReviewState.",
            recipientAgentId=agent_id,
        )
    all_items = [
        *(mem_state.baselineFindings or ()),
        *(getattr(mem_state, "addedFindings", None) or ()),
    ]
    by_id: dict[str, Any] = {}
    for item in all_items:
        if item.findingId not in by_id or getattr(item, "description", None):
            by_id[item.findingId] = item
    all_sealed_ids = tuple(
        dict.fromkeys(
            str(item.findingId).strip() for item in all_items if str(item.findingId).strip()
        )
    )
    sealed: list[dict[str, Any]] = []
    for fid in remaining:
        item = by_id.get(fid)
        desc = (getattr(item, "description", "") or "").strip() if item is not None else ""
        if not desc:
            raise _Refused(
                "scope-check-failed",
                f"Remaining finding {fid!r} lacks a sealed baseline description in memoryReviewState.",
                "Ensure every remainingFindingId is sealed in baselineFindings.",
                recipientAgentId=agent_id,
            )
        entry: dict[str, Any] = {"findingId": fid, "description": desc}
        raw_dirs = getattr(item, "directives", None)
        if raw_dirs is not None:
            entry["directives"] = [
                d.model_dump(mode="json") if hasattr(d, "model_dump") else dict(d) for d in raw_dirs
            ]
        sealed.append(entry)
    return tuple(remaining), tuple(sealed), all_sealed_ids


def _read_admitted_verdict_markdown(verdict_file: Path, agent_id: str) -> tuple[str, str]:
    from agents_remember.cli.role_message_delivery import _Refused  # noqa: PLC0415

    try:
        raw_bytes = verdict_file.read_bytes()
        text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise _Refused(
            "scope-check-failed",
            f"Cannot read admitted verdict file {verdict_file.name}: {error}",
            "Ensure the verdict Markdown file is readable UTF-8 before waking Curator.",
            recipientAgentId=agent_id,
        ) from error
    if not text.strip():
        raise _Refused(
            "scope-check-failed",
            f"Admitted verdict file {verdict_file.name} is empty; refusing repair.",
            "Write the BLOCK findings to the verdict file before waking Curator.",
            recipientAgentId=agent_id,
        )
    return hashlib.sha256(raw_bytes).hexdigest(), text


def _resolve_block_verdict_and_checkpoint(
    recipient_receipt: Mapping[str, Any],
    latest: Any,
    task_dir: Path,
    agent_id: str,
) -> tuple[WorktreeContract, str, Path, Path]:
    from agents_remember.cli.role_message_delivery import _Refused  # noqa: PLC0415
    from agents_remember.cli.role_pipeline_intake import (  # noqa: PLC0415
        resolve_verdict_file,
        verdict_file_declares_pass,
    )

    spec = recipient_receipt.get("pipelineLaunchSpec")
    contract_raw = spec.get("contractPath") if isinstance(spec, Mapping) else None
    if not isinstance(contract_raw, str) or not contract_raw.strip():
        raise _Refused(
            "scope-check-failed",
            "Guided-pipeline Curator receipt lacks a contractPath in pipelineLaunchSpec.",
            "Inspect the Curator receipt before retrying.",
            recipientAgentId=agent_id,
        )
    contract = load_contract(Path(contract_raw))
    verdict_ref = getattr(latest, "verdictRef", None)
    if not isinstance(verdict_ref, str) or not verdict_ref.strip():
        raise _Refused(
            "scope-check-failed",
            "Canonical memoryReviewState BLOCK lacks a usable verdictRef.",
            "Record verdictRef with task_doc(record_review) before waking Curator.",
            recipientAgentId=agent_id,
        )
    verdict_file = resolve_verdict_file(verdict_ref, contract, task_dir)
    if verdict_file is None:
        raise _Refused(
            "scope-check-failed",
            f"Canonical memory BLOCK verdictRef {verdict_ref!r} does not resolve to an existing file.",
            "Publish the BLOCK verdict file at the recorded verdictRef path before waking Curator.",
            recipientAgentId=agent_id,
        )
    if verdict_file_declares_pass(verdict_file):
        raise _Refused(
            "scope-check-failed",
            f"Memory BLOCK verdictRef {verdict_ref!r} declares PASS rather than BLOCK.",
            "Align the verdict file and canonical memoryReviewState before waking Curator.",
            recipientAgentId=agent_id,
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
        raise _Refused(
            "scope-check-failed",
            f"Post-MQC checkpoint is missing for round {current_round} ({ckpt_path.as_posix()}).",
            "Re-run curation or replace the Curator seat with replacesAgentId.",
            recipientAgentId=agent_id,
        )
    return contract, verdict_ref.strip(), verdict_file.resolve(), ckpt_path


def _require_completed_reviewer_sender(
    config: McpRuntimeConfig,
    sender: Any,
    recipient_receipt: dict[str, Any],
) -> tuple[str, str, TaskDocumentRef]:
    from agents_remember.cli.role_message_delivery import _Refused  # noqa: PLC0415
    from agents_remember.cli.role_pipeline_intake import (  # noqa: PLC0415
        _receipt_holder_id,
        live_leaf_seat_receipt,
    )

    status = str(recipient_receipt.get("status") or "")
    agent_id = str(recipient_receipt.get("agentId") or "")
    if status != "completed":
        raise _Refused(
            "recipient-busy" if status in {"starting", "running"} else "scope-check-failed",
            f"Guided-pipeline Curator {agent_id} is {status!r} and does not accept free-text messages.",
            "Wait for completion or inspect the canonical summary report via Result.",
            recipientAgentId=agent_id,
        )
    selection = recipient_receipt.get("selection")
    if not isinstance(selection, Mapping) or not isinstance(selection.get("taskDocumentRef"), dict):
        raise _Refused(
            "scope-check-failed",
            "Guided-pipeline Curator receipt lacks a leaf taskDocumentRef.",
            "Inspect the receipt before retrying.",
            recipientAgentId=agent_id,
        )
    reviewer_pair = live_leaf_seat_receipt(config, selection, "reviewer")
    reviewer_id = _receipt_holder_id(reviewer_pair[1]) if reviewer_pair else None
    sender_id = getattr(sender, "agent_id", None)
    if reviewer_id is None or sender_id != reviewer_id:
        raise _Refused(
            "scope-check-failed",
            "Only the leaf's current live Reviewer may deliver a canonical memory PASS or BLOCK "
            "verdict notice to a completed guided-pipeline Curator.",
            "Have the leaf Reviewer record canonical memoryReviewState and send the verdict notice.",
            recipientAgentId=agent_id,
        )
    return agent_id, str(sender_id), TaskDocumentRef.model_validate(selection["taskDocumentRef"])


def _live_memory_tree_for_receipt(receipt: Mapping[str, Any]) -> str | None:
    spec = receipt.get("pipelineLaunchSpec")
    contract_path = spec.get("contractPath") if isinstance(spec, Mapping) else None
    if not isinstance(contract_path, str) or not contract_path:
        return None
    try:
        contract = load_contract(Path(contract_path))
        if contract.memory_worktree is None or not contract.memory_worktree.is_dir():
            return None
        with TemporaryDirectory(prefix="ar-mem-pass-tree-") as tmp:
            return worktree_candidate_tree(contract.memory_worktree, Path(tmp) / "idx")
    except Exception:
        return None


def _verify_memory_tree_match(
    recipient_receipt: Mapping[str, Any],
    latest: Any,
    agent_id: str,
    *,
    label: str = "PASS",
) -> None:
    from agents_remember.cli.role_message_delivery import _Refused  # noqa: PLC0415

    outcome = recipient_receipt.get("pipelineOutcome")
    expected_tree = outcome.get("memoryTree") if isinstance(outcome, Mapping) else None
    if not expected_tree or expected_tree == "unreadable" or latest.memoryTree != expected_tree:
        raise _Refused(
            "scope-check-failed",
            f"Canonical memoryReviewState tree ({latest.memoryTree!r}) does not match the "
            f"Curator candidate memory tree ({expected_tree!r}); stale {label} refused.",
            "Record memory review against the exact candidate memory tree SHA.",
            recipientAgentId=agent_id,
        )
    live_tree = _live_memory_tree_for_receipt(recipient_receipt)
    if not live_tree or live_tree != expected_tree:
        raise _Refused(
            "scope-check-failed",
            f"Live memory worktree ({live_tree!r}) could not be verified equal to the reviewed "
            f"candidate tree ({expected_tree!r}); {label} refused.",
            "Ensure the leaf memory worktree is readable and matches the reviewed candidate tree.",
            recipientAgentId=agent_id,
        )


def _verify_memory_pass_verdict_ref(
    recipient_receipt: Mapping[str, Any],
    latest: Any,
    task_dir: Path,
    agent_id: str,
) -> None:
    from agents_remember.cli.role_message_delivery import _Refused  # noqa: PLC0415
    from agents_remember.cli.role_pipeline_intake import (  # noqa: PLC0415
        resolve_verdict_file,
        verdict_file_declares_pass,
    )

    verdict_ref = getattr(latest, "verdictRef", None)
    if not isinstance(verdict_ref, str) or not verdict_ref.strip():
        raise _Refused(
            "scope-check-failed",
            "Canonical memoryReviewState lacks a usable verdictRef.",
            "Record verdictRef with task_doc(record_review) before notifying Curator.",
            recipientAgentId=agent_id,
        )
    spec = recipient_receipt.get("pipelineLaunchSpec")
    contract_raw = spec.get("contractPath") if isinstance(spec, Mapping) else None
    if isinstance(contract_raw, str) and contract_raw:
        verdict_file = resolve_verdict_file(
            verdict_ref, load_contract(Path(contract_raw)), task_dir
        )
        if verdict_file is None or not verdict_file_declares_pass(verdict_file):
            raise _Refused(
                "scope-check-failed",
                f"Canonical memoryReviewState verdictRef {verdict_ref!r} is missing or does not "
                "declare PASS.",
                "Publish an explicit PASS memory review verdict file before notifying Curator.",
                recipientAgentId=agent_id,
            )


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    encoded = text.encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _append_pass_acknowledgement_to_report(receipt: Mapping[str, Any]) -> None:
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
    try:
        existing = path.read_text(encoding="utf-8")
        _atomic_write_text(path, existing + section)
    except OSError:
        pass


@dataclass(frozen=True, slots=True)
class _CompletedMessageCtx:
    config: McpRuntimeConfig
    call: RoleMessageCall
    resolved: Any
    recipient_path: Path
    recipient_receipt: dict[str, Any]
    agent_id: str
    sender_id: str


@dataclass(frozen=True, slots=True)
class _RepairSpawnCtx:
    config: McpRuntimeConfig
    recipient_path: Path
    expected_req: Any
    expected_agent: str
    expected_gen: Any
    trigger: VerifiedBlockTrigger
    verdict_json_path: Path
    profile_name: str


def _verify_memory_pass_state(
    resolved: Any,
    recipient_receipt: Mapping[str, Any],
    agent_id: str,
) -> tuple[Any, str]:
    from agents_remember.cli.role_message_delivery import _Refused  # noqa: PLC0415

    mem_state = resolved.document.memoryReviewState
    if mem_state is None or not mem_state.recordedRounds:
        raise _Refused(
            "scope-check-failed",
            "Canonical memoryReviewState has no recorded memory review round.",
            "Record the memory review verdict with task_doc(record_review) before notifying Curator.",
            recipientAgentId=agent_id,
        )
    if mem_state.pending or mem_state.remainingFindingIds:
        raise _Refused(
            "scope-check-failed",
            "Canonical memoryReviewState is pending or still has open findings; cannot acknowledge PASS.",
            "Close the active memory review round before sending a PASS notice.",
            recipientAgentId=agent_id,
        )
    latest = mem_state.recordedRounds[-1]
    verdict = (latest.verdict or "").strip().lower()
    if (
        latest.kind != "memory"
        or latest.findingsRemain is True
        or verdict not in {"pass", "pass-with-notes"}
    ):
        raise _Refused(
            "scope-check-failed",
            f"Latest memory review round {latest.round} is not a clean PASS "
            f"(verdict={latest.verdict!r}, findingsRemain={latest.findingsRemain}); "
            "free-text messages are refused on this seat.",
            "Record a canonical PASS, pass-with-notes, or BLOCK memory review round.",
            recipientAgentId=agent_id,
        )
    _verify_memory_pass_verdict_ref(recipient_receipt, latest, resolved.path.parent, agent_id)
    _verify_memory_tree_match(recipient_receipt, latest, agent_id, label="PASS")
    return latest, verdict


def _verify_memory_pass_round(
    config: McpRuntimeConfig,
    sender: Any,
    recipient_receipt: dict[str, Any],
) -> tuple[str, str, Any, str]:
    agent_id, sender_id, task_ref = _require_completed_reviewer_sender(
        config, sender, recipient_receipt
    )
    resolved = TaskDocumentTopology(Path(config.coordination_root)).resolve(task_ref)
    latest, verdict = _verify_memory_pass_state(resolved, recipient_receipt, agent_id)
    return agent_id, sender_id, latest, verdict


def _acknowledge_memory_pass(
    config: McpRuntimeConfig,
    call: RoleMessageCall,
    sender: Any,
    recipient_path: Path,
    recipient_receipt: dict[str, Any],
) -> dict[str, Any]:
    from agents_remember.cli.paseo_role_recipients import _archived  # noqa: PLC0415
    from agents_remember.cli.role_launch_receipts import (  # noqa: PLC0415
        _leaf_is_closing,
        _write_receipt,
    )
    from agents_remember.cli.role_message_delivery import _Refused  # noqa: PLC0415
    from agents_remember.cli.role_pipeline_intake import (  # noqa: PLC0415
        _verify_memory_pass_round as verify_pass,
    )

    agent_id, sender_id, latest, verdict = verify_pass(config, sender, recipient_receipt)
    expected_req = recipient_receipt.get("requestId")
    with exclusive_file_lock(recipient_path, "role execution receipt"):
        if not recipient_path.is_file():
            raise _archived(agent_id)
        current = json.loads(recipient_path.read_text(encoding="utf-8"))
        if (
            current.get("requestId") != expected_req
            or current.get("agentId") != agent_id
            or _leaf_is_closing(current)
            or isinstance(current.get("retiredBy"), dict)
            or str(current.get("status") or "") != "completed"
        ):
            raise _Refused(
                "scope-check-failed",
                f"Guided-pipeline Curator {agent_id} changed, closed, or retired before PASS "
                "acknowledgement could be recorded.",
                "Inspect the leaf's current Curator receipt before retrying.",
                recipientAgentId=agent_id,
            )
        prior_ack = current.get("passAcknowledged")
        if (
            isinstance(prior_ack, Mapping)
            and prior_ack.get("round") == latest.round
            and prior_ack.get("memoryTree") == latest.memoryTree
        ):
            raise _Refused(
                "scope-check-failed",
                f"Memory PASS round {latest.round} for tree {latest.memoryTree} was already "
                "acknowledged on this guided-pipeline Curator seat.",
                "Reviewer owns closeout-ready reporting after Final checks.",
                recipientAgentId=agent_id,
            )
        now = _now_iso()
        current["passAcknowledged"] = {
            "round": latest.round,
            "verdict": verdict,
            "memoryTree": latest.memoryTree,
            "verdictRef": latest.verdictRef,
            "by": sender_id,
            "at": now,
            "text": call.text,
        }
        current["updatedAt"] = now
        _write_receipt(recipient_path, current)
        _append_pass_acknowledgement_to_report(current)
        pass_snapshot = dict(current)
    from agents_remember.cli.role_pipeline_chat import (  # noqa: PLC0415
        emit_journal_event_for_receipt,
    )

    emit_journal_event_for_receipt(
        pass_snapshot,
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


def _resolve_latest_block_doc(
    config: McpRuntimeConfig,
    recipient_receipt: Mapping[str, Any],
) -> Any | None:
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


def handle_pipeline_completed_message(
    config: McpRuntimeConfig,
    call: RoleMessageCall,
    sender: Any,
    recipient_path: Path,
    recipient_receipt: dict[str, Any],
) -> dict[str, Any]:
    """Dispatch canonical Reviewer BLOCK or PASS notices addressed to a completed pipeline seat."""
    if not is_guided_pipeline_receipt(recipient_receipt):
        raise ValueError("handle_pipeline_role_message requires a guided-pipeline receipt")
    block_resolved = _resolve_latest_block_doc(config, recipient_receipt)
    if block_resolved is not None:
        agent_id, sender_id, _task_ref = _require_completed_reviewer_sender(
            config, sender, recipient_receipt
        )
        return handle_pipeline_block_message(
            _CompletedMessageCtx(
                config=config,
                call=call,
                resolved=block_resolved,
                recipient_path=recipient_path,
                recipient_receipt=recipient_receipt,
                agent_id=agent_id,
                sender_id=sender_id,
            )
        )
    return _acknowledge_memory_pass(config, call, sender, recipient_path, recipient_receipt)


def verify_memory_block_trigger(
    config: McpRuntimeConfig,
    resolved: Any,
    recipient_receipt: Mapping[str, Any],
    *,
    agent_id: str,
    sender_id: str,
) -> VerifiedBlockTrigger:
    """Authenticate canonical BLOCK against memoryReviewState, tree SHA, budget, and findings."""
    from agents_remember.cli.role_message_delivery import _Refused  # noqa: PLC0415

    mem_state = resolved.document.memoryReviewState
    if mem_state is None or not mem_state.recordedRounds:
        raise _Refused(
            "scope-check-failed",
            "Canonical memoryReviewState has no recorded memory review round.",
            "Record the memory review verdict with task_doc(record_review) before waking Curator.",
            recipientAgentId=agent_id,
        )
    latest = mem_state.recordedRounds[-1]
    verdict = (latest.verdict or "").strip().lower()
    if latest.kind != "memory" or verdict != "block":
        raise _Refused(
            "scope-check-failed",
            f"Latest memory review round {latest.round} is not a canonical BLOCK "
            f"(verdict={latest.verdict!r}).",
            "Record a canonical BLOCK verdict before triggering scoped repair.",
            recipientAgentId=agent_id,
        )
    remaining_ids, sealed_findings, all_sealed_ids = _extract_sealed_findings(
        mem_state, latest, agent_id
    )
    _check_review_round_budget(config, mem_state, latest, agent_id)
    _verify_memory_tree_match(recipient_receipt, latest, agent_id, label="BLOCK")
    contract, verdict_ref, verdict_file, ckpt_path = _resolve_block_verdict_and_checkpoint(
        recipient_receipt, latest, resolved.path.parent, agent_id
    )
    verdict_sha256, verdict_text = _read_admitted_verdict_markdown(verdict_file, agent_id)
    outcome = recipient_receipt.get("pipelineOutcome") or {}
    expected_mem = str(outcome.get("memoryTree") or "")
    expected_code = str(outcome.get("codeTree") or "")
    next_repair_round = int(recipient_receipt.get("repairRound") or 1) + 1
    return VerifiedBlockTrigger(
        agent_id=agent_id,
        sender_id=sender_id,
        review_round=latest.round,
        next_repair_round=next_repair_round,
        expected_memory_tree=expected_mem,
        expected_code_tree=expected_code,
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


def _trigger_signature(trigger: VerifiedBlockTrigger) -> dict[str, Any]:
    return {
        "reviewRound": trigger.review_round,
        "memoryTree": trigger.expected_memory_tree,
        "remainingFindingIds": sorted(trigger.remaining_finding_ids),
    }


def _same_repair_starting_seat(
    latest: dict[str, Any],
    *,
    expected_req: Any,
    expected_agent: str,
    expected_gen: Any,
    expected_round: int,
) -> bool:
    from agents_remember.cli.role_launch_receipts import _leaf_is_closing  # noqa: PLC0415

    return (
        latest.get("requestId") == expected_req
        and latest.get("agentId") == expected_agent
        and latest.get("heldStoreGeneration") == expected_gen
        and int(latest.get("repairRound") or 0) == expected_round
        and not _leaf_is_closing(latest)
        and not isinstance(latest.get("retiredBy"), dict)
        and not isinstance(latest.get("retireIntent"), dict)
        and str(latest.get("status") or "") == "starting"
        and latest.get("pipelineProcess") is None
    )


def _write_immutable_verdict_json(path: Path, payload: Mapping[str, Any]) -> str:
    """Publish an immutable write-once JSON file (``O_CREAT | O_EXCL``) and return its SHA-256."""
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (
        json.dumps(dict(payload), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    return hashlib.sha256(encoded).hexdigest()


def _write_repair_verdict_artifact(
    receipt: Mapping[str, Any],
    trigger: VerifiedBlockTrigger,
    call: RoleMessageCall,
    triggered_at: str,
) -> tuple[Path, str]:
    req_uuid = uuid.UUID(str(receipt["requestId"]))
    round_dir = pipeline_scratch_dir(
        trigger.contract.worktree_group, req_uuid, trigger.next_repair_round
    )
    verdict_path = (
        round_dir / f"repair_verdict-r{trigger.review_round}-{uuid.uuid4().hex[:8]}.json"
    ).resolve()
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
    sha256 = _write_immutable_verdict_json(verdict_path, payload)
    return verdict_path, sha256


def _spawn_repair_worker(ctx: _RepairSpawnCtx) -> None:
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415
    from agents_remember.cli.role_message_delivery import _Refused  # noqa: PLC0415
    from agents_remember.cli.role_pipeline_notifications import (  # noqa: PLC0415
        commit_and_notify_spawn_failure,
        register_pipeline_recovery_path,
    )

    recipient_path = ctx.recipient_path
    expected_req = ctx.expected_req
    expected_agent = ctx.expected_agent
    expected_gen = ctx.expected_gen
    trigger = ctx.trigger
    verdict_json_path = ctx.verdict_json_path
    profile_name = ctx.profile_name
    expected_snapshot = {
        "requestId": expected_req,
        "agentId": expected_agent,
        "heldStoreGeneration": expected_gen,
        "repairRound": trigger.next_repair_round,
        "pipelineProcess": None,
    }
    register_pipeline_recovery_path(ctx.config.coordination_root, recipient_path, expected_snapshot)

    def _publish_identity(identity: dict[str, Any]) -> None:
        with exclusive_file_lock(recipient_path, "role execution receipt"):
            latest = json.loads(recipient_path.read_text(encoding="utf-8"))
            if not _same_repair_starting_seat(
                latest,
                expected_req=expected_req,
                expected_agent=expected_agent,
                expected_gen=expected_gen,
                expected_round=trigger.next_repair_round,
            ):
                raise RuntimeError(
                    "Leaf seat closed, retired, or changed before repair PID publication."
                )
            ts = _now_iso()
            latest["pipelineProcess"] = identity
            latest["status"] = "running"
            latest["startedAt"] = ts
            latest["updatedAt"] = ts
            latest["detail"] = (
                f"Guided curation pipeline repairing round {trigger.next_repair_round} "
                f"({profile_name}, findings={', '.join(trigger.remaining_finding_ids)})."
            )
            apply_observed_pipeline_choices(latest)
            _write_receipt(recipient_path, latest)
            publish_receipt_role_agent(ctx.config, latest)

    try:
        spawn_pipeline_execution(
            recipient_path,
            publish_identity=_publish_identity,
            repair_verdict_path=verdict_json_path,
        )
    except Exception as error:
        commit_and_notify_spawn_failure(
            ctx.config,
            recipient_path,
            expected_snapshot,
            detail=f"Failed to start detached repair worker: {error}",
        )
        raise _Refused(
            "scope-check-failed",
            f"spawn_failed: Failed to start guided-pipeline scoped repair worker: {error}",
            "Inspect the Curator receipt or replace the seat with replacesAgentId.",
            recipientAgentId=expected_agent,
        ) from error


def _admit_repair_under_lock(
    msg: _CompletedMessageCtx,
    trigger: VerifiedBlockTrigger,
    sig: dict[str, Any],
    now: str,
    *,
    observer_outcome: Any = None,
) -> tuple[Path, Any, Any, str]:
    from agents_remember.cli.paseo_role_recipients import _archived  # noqa: PLC0415
    from agents_remember.cli.role_launch_receipts import (  # noqa: PLC0415
        _leaf_is_closing,
        _write_receipt,
    )
    from agents_remember.cli.role_message_delivery import _Refused  # noqa: PLC0415

    recipient_path, recipient_receipt, agent_id = (
        msg.recipient_path,
        msg.recipient_receipt,
        msg.agent_id,
    )
    expected_req = recipient_receipt.get("requestId")
    expected_gen = recipient_receipt.get("heldStoreGeneration")
    profile_name = str(recipient_receipt.get("pipelineProfile") or "unknown")
    with exclusive_file_lock(recipient_path, "role execution receipt"):
        if not recipient_path.is_file():
            raise _archived(agent_id)
        current = json.loads(recipient_path.read_text(encoding="utf-8"))
        if (
            current.get("requestId") != expected_req
            or current.get("agentId") != agent_id
            or current.get("heldStoreGeneration") != expected_gen
            or _leaf_is_closing(current)
            or isinstance(current.get("retiredBy"), dict)
            or str(current.get("status") or "") != "completed"
        ):
            raise _Refused(
                "scope-check-failed",
                f"Guided-pipeline Curator {agent_id} changed, closed, or retired before "
                "repair could start.",
                "Inspect the leaf's current Curator receipt before retrying.",
                recipientAgentId=agent_id,
            )
        handled = list(current.get("repairTriggersHandled") or ())
        if sig in handled:
            raise _Refused(
                "scope-check-failed",
                f"Memory BLOCK round {trigger.review_round} for tree "
                f"{trigger.expected_memory_tree} was already triggered on this Curator seat "
                "(replay refused).",
                "Wait for the repair candidate or record a new memory review round.",
                recipientAgentId=agent_id,
            )
        try:
            verdict_json_path, verdict_sha256 = _write_repair_verdict_artifact(
                current, trigger, msg.call, now
            )
        except FileExistsError as err:
            raise _Refused(
                "scope-check-failed",
                f"Immutable repair verdict for round {trigger.next_repair_round} already exists "
                "(replay or racing wake refused).",
                "Inspect the leaf's current Curator receipt before retrying.",
                recipientAgentId=agent_id,
            ) from err
        current["repairTriggersHandled"] = [*handled, sig]
        current["expectedMemoryTree"] = trigger.expected_memory_tree
        current["repairRound"] = trigger.next_repair_round
        current["repairVerdictPath"] = verdict_json_path.as_posix()
        current["repairVerdictSha256"] = verdict_sha256
        current["status"] = "starting"
        current["startingAt"] = now
        current["updatedAt"] = now
        current.pop("pipelineProcess", None)
        current.pop("terminalObservedAt", None)
        current["detail"] = (
            f"Starting scoped Reviewer MF-* repair (round {trigger.next_repair_round}, "
            f"findings={', '.join(trigger.remaining_finding_ids)})."
        )
        if observer_outcome is not None:
            from agents_remember.cli.role_pipeline_chat import (  # noqa: PLC0415
                apply_observer_outcome_to_receipt,
            )

            apply_observer_outcome_to_receipt(current, observer_outcome)
        _write_receipt(recipient_path, current)
        publish_receipt_role_agent(msg.config, current)
    return verdict_json_path, expected_req, expected_gen, profile_name


def handle_pipeline_block_message(msg: _CompletedMessageCtx) -> dict[str, Any]:
    """Authenticate a canonical Reviewer BLOCK and spawn scoped repair on the same Curator seat."""
    from agents_remember.cli.role_message_delivery import _Refused  # noqa: PLC0415
    from agents_remember.cli.role_pipeline_chat import (  # noqa: PLC0415
        ObserverAttachError,
        RepairRoundObserverRequest,
        reconfirm_observer_for_repair_round,
    )

    trigger = verify_memory_block_trigger(
        msg.config,
        msg.resolved,
        msg.recipient_receipt,
        agent_id=msg.agent_id,
        sender_id=msg.sender_id,
    )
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
        raise _Refused(
            "host-unreachable",
            f"Could not re-confirm foreground Curator observer before repair round "
            f"{trigger.next_repair_round}: {error}",
            "Restore Paseo / observer availability and retry the same BLOCK message.",
            recipientAgentId=msg.agent_id,
        ) from error
    sig = _trigger_signature(trigger)
    verdict_json_path, expected_req, expected_gen, profile_name = _admit_repair_under_lock(
        msg, trigger, sig, _now_iso(), observer_outcome=observer_outcome
    )
    _spawn_repair_worker(
        _RepairSpawnCtx(
            config=msg.config,
            recipient_path=msg.recipient_path,
            expected_req=expected_req,
            expected_agent=msg.agent_id,
            expected_gen=expected_gen,
            trigger=trigger,
            verdict_json_path=verdict_json_path,
            profile_name=profile_name,
        )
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


__all__ = [
    "REPAIR_VERDICT_FILENAME",
    "REPAIR_VERDICT_SCHEMA",
    "VerifiedBlockTrigger",
    "handle_pipeline_block_message",
    "handle_pipeline_completed_message",
    "verify_memory_block_trigger",
]
