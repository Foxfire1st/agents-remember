"""Checked Reviewer intake, standalone mode, direct candidate delivery, and PASS handling.

Separates reservation from Reviewer-checked code PASS intake and execution, delivers completed
memory candidates directly to the live Reviewer seat (with visible ``pendingDelivery`` and
live-Manager fallback), and verifies canonical ``memoryReviewState`` PASS messages.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from agents_remember.application.role_launch_context import RoleLaunchContext
from agents_remember.application.task_docs.task_doc_route_review import (
    candidate_identity_for_review,
)
from agents_remember.cli.role_activity import publish_receipt_role_agent
from agents_remember.cli.role_pipeline_seat import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    apply_observed_pipeline_choices,
    pipeline_receipt_environment,
    spawn_pipeline_execution,
)
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.role_agents import RoleMessageCall
from agents_remember.models.role_launcher import RoleSelection
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.document_refs import TaskDocumentTopology
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

INTAKE_REVIEWER_CHECKED = "reviewer-checked"
INTAKE_STANDALONE_DASHBOARD = "standalone-dashboard"
DELIVERED_AS_TRIGGER = "delivered-as-trigger"

_TABLE_VERDICT_RE = re.compile(
    r"^\|\s*(?:\*\*)?(?:recommendation|verdict|overall)(?:\*\*)?\s*\|\s*"
    r"(?:\*\*)?(PASS(?:\s+WITH\s+NOTES|-WITH-NOTES)?|BLOCK)(?:\*\*)?"
    r"(?:\s*[—\-:(,][^|]*)?\s*\|",
    re.IGNORECASE,
)
_LINE_VERDICT_RE = re.compile(
    r"^(?:#+\s*)?(?:\*\*)?(?:recommendation|verdict|overall)"
    r"(?:\s*[:=-]\s*\*\*|\*\*\s*[:=-]|\s*[:=-])\s*(?:\*\*)?"
    r"(PASS(?:\s+WITH\s+NOTES|-WITH-NOTES)?|BLOCK)\b",
    re.IGNORECASE,
)
_VERDICT_HEADING_RE = re.compile(
    r"^#+\s*(?:recommendation|verdict|overall)\s*$",
    re.IGNORECASE,
)
_BARE_VERDICT_VALUE_RE = re.compile(
    r"^(?:\*\*)?(PASS(?:\s+WITH\s+NOTES|-WITH-NOTES)?|BLOCK)(?:\*\*)?(?:\s*$|\s*[—\-:(])",
    re.IGNORECASE,
)
_PRODUCER_CHECK_RE = re.compile(
    r"\b(?:handoff-check|producer(?:\s+list|\s+check|-list)|curator\s+handoff)\b",
    re.IGNORECASE,
)
_PRODUCER_AFFIRM_RE = re.compile(
    r"\b(?:pass(?:ed)?|verified|clean(?:ly)?|ok|confirmed|complete(?:d)?|green|ready|matched|checked)\b",
    re.IGNORECASE,
)
_PRODUCER_NEGATION_RE = re.compile(
    r"\b(?:fail(?:ed|ure|ing)?|block(?:ed)?|missing|not\s+(?:verified|checked|run|pass(?:ed)?|ready)"
    r"|do\s+not\s+start|pending|unverified|incomplete|refused|mismatch|error|stale|drift)\b",
    re.IGNORECASE,
)


class PipelineIntakeError(ValueError):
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "round": self.round_number,
            "verdictRef": self.verdict_ref,
            "verdictPath": self.verdict_path,
            "candidateIdentity": self.candidate_identity,
            "reviewerAgentId": self.reviewer_agent_id,
            "producerListChecked": self.producer_list_checked,
        }


def inspect_leaf_seat_receipt(
    config: McpRuntimeConfig,
    selection: RoleSelection | Mapping[str, Any],
    role: str,
) -> tuple[str, tuple[Path, dict[str, Any]] | str | None]:
    """Classify a leaf seat receipt as ``('live', (path, rec))``, ``('absent', None)``, or ``('unreadable', detail)``."""
    from agents_remember.cli.role_launch_receipts import (  # noqa: PLC0415
        _leaf_is_closing,
        _read_receipt,
        _receipt_path,
    )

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
        return ("unreadable", str(error.detail))
    except (OSError, ValueError) as error:
        return ("unreadable", str(error))
    if receipt is None:
        return ("absent", None)
    if isinstance(receipt.get("retiredBy"), dict) or _leaf_is_closing(receipt):
        return ("absent", None)
    if str(receipt.get("status")) == "rejected":
        return ("absent", None)
    return ("live", (path, receipt))


def live_leaf_seat_receipt(
    config: McpRuntimeConfig,
    selection: RoleSelection | Mapping[str, Any],
    role: str,
) -> tuple[Path, dict[str, Any]] | None:
    """Return ``(path, receipt)`` for an unretired, non-closing ``role`` seat on the same leaf."""
    state, payload = inspect_leaf_seat_receipt(config, selection, role)
    return payload if state == "live" and isinstance(payload, tuple) else None


def _existing_under(base: Path, rel: str) -> Path | None:
    resolved_base = base.resolve()
    path = (resolved_base / rel).resolve()
    return path if path.is_relative_to(resolved_base) and path.is_file() else None


def resolve_verdict_file(
    verdict_ref: str,
    contract: WorktreeContract,
    task_dir: Path,
) -> Path | None:
    """Resolve a recorded ``verdictRef`` to an existing regular file under admitted roots."""
    cleaned = verdict_ref.strip()
    if not cleaned:
        return None
    candidate = Path(cleaned)
    if candidate.is_absolute():
        return candidate if candidate.is_file() else None
    search_pairs: list[tuple[Path, str]]
    if cleaned.startswith("role-reports/"):
        search_pairs = [(contract.worktree_group / "role-reports", cleaned[len("role-reports/") :])]
    elif cleaned.startswith("notes/reports/"):
        rel = cleaned[len("notes/reports/") :]
        search_pairs = [
            (task_dir / "notes" / "reports", rel),
            (contract.worktree_group / "role-reports", rel),
        ]
    else:
        search_pairs = [(contract.worktree_group, cleaned), (task_dir, cleaned)]
    for base, rel in search_pairs:
        found = _existing_under(base, rel)
        if found is not None:
            return found
    return None


def _extract_verdict_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    awaiting_heading_value = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if awaiting_heading_value:
            awaiting_heading_value = False
            bare = _BARE_VERDICT_VALUE_RE.match(line)
            if bare is not None:
                tokens.append(bare.group(1).upper())
                continue
        if _VERDICT_HEADING_RE.match(line):
            awaiting_heading_value = True
            continue
        match = _TABLE_VERDICT_RE.match(line) or _LINE_VERDICT_RE.match(line)
        if match is not None:
            tokens.append(match.group(1).upper())
    return tokens


_ROUND_SECTION_HEADING_RE = re.compile(r"^#{1,3}\s+.*\bround\s+\d+\b", re.IGNORECASE)


def _latest_round_section(text: str) -> str:
    """Return the latest explicit ``Round N`` section of a cumulative verdict file, else full text."""
    lines = text.splitlines()
    starts = [
        idx for idx, line in enumerate(lines) if _ROUND_SECTION_HEADING_RE.match(line.strip())
    ]
    if len(starts) <= 1:
        return text
    return "\n".join(lines[starts[-1] :])


def verdict_file_declares_pass(path: Path) -> bool:
    """Return True only when the latest round section explicitly declares PASS (no same-round BLOCK)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    tokens = _extract_verdict_tokens(_latest_round_section(text))
    if not tokens:
        return False
    return all(token.startswith("PASS") for token in tokens)


def _text_confirms_producer_list(text: str) -> bool:
    """Return True only when a line affirmatively confirms handoff-check / producer list."""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or not _PRODUCER_CHECK_RE.search(line):
            continue
        if _PRODUCER_NEGATION_RE.search(line):
            continue
        if _PRODUCER_AFFIRM_RE.search(line):
            return True
    return False


def _freeze_anchors(verdict_path: Path, candidate_identity: str, candidate_tree: str) -> list[str]:
    anchors = [tok for tok in (candidate_identity, verdict_path.name, candidate_tree) if tok]
    if candidate_identity.startswith("candidate-v1:"):
        digest = candidate_identity.split(":", 1)[1]
        if len(digest) >= 12:
            anchors.append(f"candidate-v1:{digest[:12]}")
    if len(candidate_tree) >= 12:
        anchors.append(candidate_tree[:12])
    return anchors


def _verdict_or_enclosure_confirms_producer_list(
    verdict_path: Path,
    contract: WorktreeContract,
    *,
    candidate_identity: str = "",
    candidate_tree: str = "",
) -> bool:
    try:
        text = verdict_path.read_text(encoding="utf-8")
    except OSError:
        return False
    if _text_confirms_producer_list(text):
        return True
    reports_root = contract.worktree_group / "role-reports"
    if not reports_root.is_dir():
        return False
    anchors = _freeze_anchors(verdict_path, candidate_identity, candidate_tree)
    for candidate in reports_root.rglob("*handoff*"):
        if not candidate.is_file():
            continue
        try:
            body = candidate.read_text(encoding="utf-8")
        except OSError:
            continue
        if _text_confirms_producer_list(body) and any(a in body for a in anchors):
            return True
    return False


@dataclass(frozen=True, slots=True)
class IntakeCheckContext:
    """Optional Reviewer receipt and trigger messages for held-seat intake verification."""

    reviewer_receipt: Mapping[str, Any] | None = None
    trigger_messages: Sequence[Mapping[str, Any]] | None = None
    require_reviewer_sender: bool = False


def _validate_review_state_pass(state: Any) -> tuple[int, str, str]:
    if state is None or state.round < 1 or not state.recordedRounds:
        raise PipelineIntakeError(
            "Code review has not recorded a completed PASS round on this leaf yet."
        )
    if state.pending:
        raise PipelineIntakeError(
            f"Code review round {state.round} is still pending; cannot start guided curation."
        )
    if state.remainingFindingIds:
        raise PipelineIntakeError(
            "Code review still has open findings: " + ", ".join(state.remainingFindingIds)
        )
    latest = state.recordedRounds[-1]
    if latest.kind != "code" or latest.findingsRemain is not False:
        raise PipelineIntakeError(
            f"Latest code review round {latest.round} did not close cleanly "
            f"(findingsRemain={latest.findingsRemain})."
        )
    if not isinstance(latest.verdictRef, str) or not latest.verdictRef.strip():
        raise PipelineIntakeError(
            f"Latest code review round {latest.round} has no verdictRef; "
            "an empty ID set alone does not prove PASS."
        )
    if not isinstance(state.candidateIdentity, str) or not state.candidateIdentity.strip():
        raise PipelineIntakeError(
            "Code reviewState has no recorded candidateIdentity; cannot verify the reviewed code tree."
        )
    return latest.round, latest.verdictRef, state.candidateIdentity


def verify_code_pass_evidence(
    config: McpRuntimeConfig,
    task_ref: TaskDocumentRef,
    contract: WorktreeContract,
    check: IntakeCheckContext | None = None,
) -> CodePassEvidence:
    """Verify actual code PASS evidence: reviewState + live candidateIdentity + explicit PASS."""
    resolved = TaskDocumentTopology(Path(config.coordination_root)).resolve(task_ref)
    round_num, verdict_ref, recorded_identity = _validate_review_state_pass(
        resolved.document.reviewState
    )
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
    if not verdict_file_declares_pass(verdict_path):
        raise PipelineIntakeError(
            f"Code review verdict file {verdict_ref!r} does not declare an explicit PASS "
            "(a BLOCK verdict with zero remaining finding IDs never proves PASS)."
        )
    if contract.memory_worktree is None or not contract.memory_worktree.is_dir():
        raise PipelineIntakeError("The leaf enclosure memory worktree is missing or unreadable.")
    ctx = check or IntakeCheckContext()
    reviewer_id = _receipt_holder_id(ctx.reviewer_receipt)
    if ctx.require_reviewer_sender:
        producer_checked = _verify_reviewer_trigger_messages(
            ctx.trigger_messages or (), reviewer_id=reviewer_id, verdict_ref=verdict_ref
        )
    else:
        cand_tree = str(getattr(resolved.document.reviewState, "candidateTree", "") or "")
        producer_checked = _verdict_or_enclosure_confirms_producer_list(
            verdict_path, contract, candidate_identity=live_identity, candidate_tree=cand_tree
        )
        if not producer_checked:
            raise PipelineIntakeError(
                f"Code review PASS verdict {verdict_ref!r} does not record a verified "
                "handoff-check / producer list confirmation; cannot start guided curation."
            )
    return CodePassEvidence(
        round_number=round_num,
        verdict_ref=verdict_ref,
        verdict_path=verdict_path.as_posix(),
        candidate_identity=live_identity,
        reviewer_agent_id=reviewer_id,
        producer_list_checked=producer_checked,
    )


def preflight_held_pipeline_intake(
    config: McpRuntimeConfig,
    sender: Any,
    recipient_receipt: Mapping[str, Any],
    message_text: str,
) -> dict[str, Any] | None:
    """Refuse premature/non-Reviewer wake to a held pipeline seat before filing any message."""
    selection = recipient_receipt.get("selection")
    spec = recipient_receipt.get("pipelineLaunchSpec")
    agent_id = str(recipient_receipt.get("agentId") or "")
    if (
        not isinstance(selection, Mapping)
        or not isinstance(selection.get("taskDocumentRef"), dict)
        or not isinstance(spec, Mapping)
        or not isinstance(spec.get("contractPath"), str)
    ):
        return {
            "ok": False,
            "status": "refused",
            "refusal": "scope-check-failed",
            "recipientAgentId": agent_id,
            "detail": "The held guided-pipeline Curator seat is missing launch or leaf selection data.",
            "nextAction": "Inspect the held Curator receipt or start a fresh Curator seat after code PASS.",
        }
    task_ref = TaskDocumentRef.model_validate(selection["taskDocumentRef"])
    try:
        contract = load_contract(Path(spec["contractPath"]))
    except Exception as error:
        return {
            "ok": False,
            "status": "refused",
            "refusal": "scope-check-failed",
            "recipientAgentId": agent_id,
            "detail": f"Guided-pipeline Curator contract could not be loaded: {error}",
            "nextAction": "Repair or verify the leaf series contract before notifying Curator.",
        }
    reviewer_pair = live_leaf_seat_receipt(config, selection, "reviewer")
    trigger = [
        {
            "senderAgentId": getattr(sender, "agent_id", None),
            "senderRole": getattr(sender, "role", None),
            "text": message_text,
        }
    ]
    try:
        verify_code_pass_evidence(
            config,
            task_ref,
            contract,
            IntakeCheckContext(
                reviewer_receipt=reviewer_pair[1] if reviewer_pair else None,
                trigger_messages=trigger,
                require_reviewer_sender=True,
            ),
        )
    except PipelineIntakeError as error:
        return {
            "ok": False,
            "status": "refused",
            "refusal": "scope-check-failed",
            "recipientAgentId": agent_id,
            "detail": f"Guided-pipeline Curator intake refused: {error}",
            "nextAction": (
                "Record a passing code review round and send a Reviewer message citing the "
                "PASS verdictRef and handoff-check verification."
            ),
        }
    return None


def _receipt_holder_id(receipt: Mapping[str, Any] | None) -> str | None:
    if not isinstance(receipt, Mapping):
        return None
    execution = receipt.get("execution")
    if isinstance(execution, Mapping):
        exec_id = execution.get("agentId")
        if isinstance(exec_id, str) and exec_id:
            return exec_id
    agent_id = receipt.get("agentId")
    return agent_id if isinstance(agent_id, str) and agent_id else None


def _verify_reviewer_trigger_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    reviewer_id: str | None,
    verdict_ref: str,
) -> bool:
    if not messages:
        raise PipelineIntakeError("No Reviewer intake message was supplied to open the held seat.")
    if reviewer_id is None:
        raise PipelineIntakeError(
            "No live checked Reviewer seat exists on this leaf to authorize held Curator intake."
        )
    sender_matched = False
    verdict_referenced = False
    producer_checked = False
    verdict_name = Path(verdict_ref).name
    for row in messages:
        sender = row.get("senderAgentId") or row.get("sender_agent_id")
        role = row.get("senderRole") or row.get("sender_role")
        text = str(row.get("text") or "")
        if sender == reviewer_id or (role == "reviewer" and sender is None):
            sender_matched = True
            if verdict_ref in text or (verdict_name and verdict_name in text):
                verdict_referenced = True
            if _text_confirms_producer_list(text):
                producer_checked = True
    if not sender_matched:
        raise PipelineIntakeError(
            f"Held guided-pipeline Curator requires checked intake from the leaf's live Reviewer "
            f"(agent {reviewer_id}); a premature or non-Reviewer wake cannot start Stage 0."
        )
    if not producer_checked or not verdict_referenced:
        raise PipelineIntakeError(
            "Reviewer intake message must explicitly cite the verified PASS verdict "
            f"({verdict_ref!r}) and producer-list / handoff-check verification; generic Reviewer "
            "messages cannot start Stage 0."
        )
    return True


def determine_direct_start_intake(
    config: McpRuntimeConfig,
    context: RoleLaunchContext,
    contract: WorktreeContract,
    *,
    started_by: Any,
) -> tuple[str, dict[str, Any]]:
    """Classify direct start as ``reviewer-checked`` (enforced) or ``standalone-dashboard``."""
    if context.effective_task is None:
        raise HTTPException(
            status_code=409, detail="Guided curation pipeline requires a leaf task selection."
        )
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
    batch: Any, messages: Sequence[Mapping[str, Any]]
) -> tuple[CodePassEvidence | None, dict[str, Any] | None]:
    spec = batch.receipt.get("pipelineLaunchSpec")
    selection = batch.receipt.get("selection")
    task_ref_raw = selection.get("taskDocumentRef") if isinstance(selection, dict) else None
    if not isinstance(spec, dict) or not isinstance(spec.get("contractPath"), str):
        return None, {
            "outcome": "cannot-open",
            "detail": "The held guided-pipeline seat has no valid pipelineLaunchSpec.",
        }
    if not isinstance(task_ref_raw, dict):
        return None, {
            "outcome": "cannot-open",
            "detail": "The held guided-pipeline seat has no leaf taskDocumentRef.",
        }
    task_ref = TaskDocumentRef.model_validate(task_ref_raw)
    contract = load_contract(Path(spec["contractPath"]))
    reviewer_pair = live_leaf_seat_receipt(batch.config, selection, "reviewer")
    try:
        evidence = verify_code_pass_evidence(
            batch.config,
            task_ref,
            contract,
            IntakeCheckContext(
                reviewer_receipt=reviewer_pair[1] if reviewer_pair else None,
                trigger_messages=messages,
                require_reviewer_sender=True,
            ),
        )
    except PipelineIntakeError as error:
        return None, {
            "outcome": "cannot-open",
            "detail": f"Guided-pipeline Curator intake refused: {error}",
        }
    return evidence, None


def _spawn_opened_pipeline(
    batch: Any, write_receipt: Any, leaf_is_closing: Any
) -> dict[str, Any] | None:
    from agents_remember.cli.role_pipeline_notifications import (  # noqa: PLC0415
        commit_and_notify_spawn_failure,
        register_pipeline_recovery_path,
        same_live_pipeline_execution,
    )

    _ = leaf_is_closing
    register_pipeline_recovery_path(batch.config.coordination_root, batch.path, batch.receipt)

    def _same_open_seat(latest: Mapping[str, Any]) -> bool:
        return (
            same_live_pipeline_execution(latest, batch.receipt, require_starting=False)
            and latest.get("pipelineProcess") is None
            and str(latest.get("status") or "") in {"held", "starting"}
        )

    def _publish(identity: dict[str, Any]) -> None:
        with exclusive_file_lock(batch.path, "role execution receipt"):
            latest = json.loads(batch.path.read_text(encoding="utf-8"))
            if not _same_open_seat(latest):
                raise RuntimeError("Leaf seat closed, retired, or changed before PID publication.")
            now = _now_iso()
            latest["pipelineProcess"] = identity
            latest["status"] = "running"
            latest["heldSeat"] = False
            if latest.get("hostAgentExists") is not True:
                latest["execution"] = {
                    "kind": GUIDED_PIPELINE_EXECUTION_KIND,
                    "agentId": str(latest.get("agentId") or batch.agent_id),
                }
            latest["openedHeldAt"] = now
            latest["updatedAt"] = now
            latest["detail"] = (
                f"Guided curation pipeline running ({latest.get('pipelineProfile')})."
            )
            apply_observed_pipeline_choices(latest)
            write_receipt(batch.path, latest)
            publish_receipt_role_agent(batch.config, latest)

    try:
        spawn_pipeline_execution(batch.path, publish_identity=_publish)
    except Exception as error:
        commit_and_notify_spawn_failure(
            batch.config,
            batch.path,
            batch.receipt,
            detail=f"Failed to start detached guided curation worker: {error}",
        )
        return {
            "outcome": "open-failed",
            "detail": f"Failed to start guided curation pipeline: {error}",
        }
    return None


def open_held_pipeline_seat(batch: Any) -> dict[str, Any]:
    """Open a held guided-pipeline Curator seat after closing fence & checked Reviewer intake."""
    from agents_remember.cli.role_held_messages import (  # noqa: PLC0415
        _confirmed,
        _stage_batch_ends,
    )
    from agents_remember.cli.role_held_store import (  # noqa: PLC0415
        HeldSeatClosed,
        _release_claim,
        _remove_ids,
        open_held_store,
    )
    from agents_remember.cli.role_launch_receipts import (  # noqa: PLC0415
        _leaf_is_closing,
        _write_receipt,
    )

    messages = _confirmed(batch)
    with open_held_store(batch.ref) as transaction:
        if _leaf_is_closing(transaction.receipt):
            raise HeldSeatClosed(batch.agent_id, "closed")
    evidence, refusal = _verify_held_pipeline_batch(batch, messages)
    if refusal is not None or evidence is None:
        _release_claim(batch.ref, batch.claim)
        return refusal or {"outcome": "cannot-open", "detail": "Pipeline intake failed."}
    with open_held_store(batch.ref) as transaction:
        current = transaction.receipt
        if _leaf_is_closing(current):
            raise HeldSeatClosed(batch.agent_id, "closed")
        now_starting = _now_iso()
        current["status"] = "starting"
        current["startingAt"] = now_starting
        current["intakeMode"] = INTAKE_REVIEWER_CHECKED
        current["intakeEvidence"] = evidence.to_dict()
        current["updatedAt"] = now_starting
        _write_receipt(batch.path, current)
        publish_receipt_role_agent(batch.config, current)
        starting_snapshot = dict(current)
    from agents_remember.cli.role_pipeline_chat import (  # noqa: PLC0415
        ObserverAttachError,
        commit_observer_attachment_to_receipt,
        emit_journal_event_for_receipt,
        ensure_pipeline_observer,
    )

    try:
        observer = ensure_pipeline_observer(
            batch.config, batch.path, starting_snapshot, intake_mode=INTAKE_REVIEWER_CHECKED
        )
        attached_receipt = commit_observer_attachment_to_receipt(
            batch.config, batch.path, starting_snapshot, observer
        )
    except ObserverAttachError as error:
        with open_held_store(batch.ref) as transaction:
            rec = transaction.receipt
            if rec.get("status") == "starting" and rec.get("pipelineProcess") is None:
                rec["status"] = "held"
                rec.pop("startingAt", None)
                rec["updatedAt"] = _now_iso()
                _write_receipt(batch.path, rec)
                publish_receipt_role_agent(batch.config, rec)
        _release_claim(batch.ref, batch.claim)
        return {"outcome": "open-failed", "detail": str(error)}
    ev_round = int(getattr(evidence, "round_number", 1) or 1)
    emit_journal_event_for_receipt(
        attached_receipt,
        "message_received",
        senderRole="reviewer",
        senderAgentId=str(getattr(evidence, "reviewer_agent_id", "") or ""),
        verdict="code-pass",
        reviewRound=ev_round,
        detail=f"Reviewer code PASS round {ev_round} verified; starting curation.",
    )
    spawn_error = _spawn_opened_pipeline(batch, _write_receipt, _leaf_is_closing)
    if spawn_error is not None:
        _release_claim(batch.ref, batch.claim)
        return spawn_error
    _stage_batch_ends(batch, messages, DELIVERED_AS_TRIGGER)
    removed = _remove_ids(batch.ref, {row["id"] for row in messages}, batch.claim)
    agent_id = str(attached_receipt.get("agentId") or batch.agent_id)
    opened_exec = attached_receipt.get("execution") or {
        "kind": GUIDED_PIPELINE_EXECUTION_KIND,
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


def resolve_live_manager_id(config: McpRuntimeConfig, receipt: Mapping[str, Any]) -> str | None:
    """Resolve current live Manager for the master (never returning an archived parent)."""
    from agents_remember.cli.role_pipeline_notifications import (  # noqa: PLC0415
        resolve_live_manager_recipient,
    )

    resolved = resolve_live_manager_recipient(config, receipt)
    return resolved.agent_id if resolved.state == "live" else None


@dataclass(frozen=True, slots=True)
class CandidateArtifacts:
    """Artifacts carried in a candidate memory-review handoff."""

    code_tree: str
    memory_tree: str
    report_path: str
    message_id: str | None = None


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
        config, receipt, CandidateArtifacts(code_tree, memory_tree, report_path)
    )


def deliver_candidate_artifacts_to_reviewer(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    artifacts: CandidateArtifacts,
) -> dict[str, Any]:
    """Deliver completed memory candidate directly to the leaf's live Reviewer seat."""
    from agents_remember.cli.paseo_role_tools import send_role_message  # noqa: PLC0415
    from agents_remember.cli.role_pipeline_notifications import (  # noqa: PLC0415
        is_standalone_pipeline_receipt,
    )

    selection = receipt.get("selection")
    if not isinstance(selection, Mapping):
        return _pending_delivery("The pipeline receipt has no leaf selection.", artifacts)
    reviewer_pair = live_leaf_seat_receipt(config, selection, "reviewer")
    reviewer_id = _receipt_holder_id(reviewer_pair[1]) if reviewer_pair else None
    if reviewer_id is None:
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
            environment=_curator_sender_environment(receipt),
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
        held_reason = str(answer.get("heldReason") or "")
        dstate = (
            "permission-pending"
            if status == "permission-pending" or held_reason == "permission-pending"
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


def _curator_sender_environment(receipt: Mapping[str, Any]) -> dict[str, str]:
    return pipeline_receipt_environment(receipt)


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


def _live_memory_tree_for_receipt(receipt: Mapping[str, Any]) -> str | None:
    from agents_remember.cli.role_pipeline_repair import (  # noqa: PLC0415
        _live_memory_tree_for_receipt as _impl,
    )

    return _impl(receipt)


def _verify_memory_tree_match(
    recipient_receipt: Mapping[str, Any],
    latest: Any,
    agent_id: str,
) -> None:
    from agents_remember.cli.role_pipeline_repair import (  # noqa: PLC0415
        _verify_memory_tree_match as _impl,
    )

    _impl(recipient_receipt, latest, agent_id)


def _verify_memory_pass_round(
    config: McpRuntimeConfig,
    sender: Any,
    recipient_receipt: dict[str, Any],
) -> tuple[str, str, Any, str]:
    from agents_remember.cli.role_pipeline_repair import (  # noqa: PLC0415
        _verify_memory_pass_round as _impl,
    )

    return _impl(config, sender, recipient_receipt)


def handle_pipeline_role_message(
    config: McpRuntimeConfig,
    call: RoleMessageCall,
    sender: Any,
    recipient_path: Path,
    recipient_receipt: dict[str, Any],
) -> dict[str, Any]:
    """Handle ``role_message`` addressed to a non-held guided-pipeline Curator seat.

    Delegates to :mod:`agents_remember.cli.role_pipeline_repair` so canonical
    Reviewer memory BLOCK and PASS handling live together while keeping this
    intake module compact.
    """
    from agents_remember.cli.role_pipeline_repair import (  # noqa: PLC0415
        handle_pipeline_completed_message,
    )

    return handle_pipeline_completed_message(
        config, call, sender, recipient_path, recipient_receipt
    )


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


__all__ = [
    "DELIVERED_AS_TRIGGER",
    "INTAKE_REVIEWER_CHECKED",
    "INTAKE_STANDALONE_DASHBOARD",
    "CandidateArtifacts",
    "CodePassEvidence",
    "IntakeCheckContext",
    "PipelineIntakeError",
    "deliver_candidate_to_reviewer",
    "determine_direct_start_intake",
    "handle_pipeline_role_message",
    "live_leaf_seat_receipt",
    "open_held_pipeline_seat",
    "preflight_held_pipeline_intake",
    "resolve_live_manager_id",
    "resolve_verdict_file",
    "verdict_file_declares_pass",
    "verify_code_pass_evidence",
]
