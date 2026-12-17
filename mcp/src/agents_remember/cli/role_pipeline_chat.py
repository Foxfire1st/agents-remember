"""Foreground Paseo observer chat seat lifecycle for guided-pipeline Curators.

Owns fail-closed foreground ``ar-curator-observer`` seat creation, identity and readback
confirmation, repair-round observer re-confirmation, and outer observer archive settlement.
State-root JSONL journal and binding persistence live in ``role_pipeline_journal.py``.
"""

from __future__ import annotations

import contextlib
import json
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.cli.paseo_bridge import PaseoBridgeFailure, bridge_call
from agents_remember.cli.paseo_launch import CURATOR_OBSERVER_PROVIDER, PASEO_AGENT_KIND
from agents_remember.cli.role_pipeline_journal import (
    OBSERVER_BINDING_SCHEMA,
    ObserverAttachError,
    ObserverBindingSpec,
    PipelineJournalWriter,
    ar_state_root,
    emit_journal_event_for_receipt,
    journal_writer_for_receipt,
    mark_observer_binding_closed,
    pipeline_binding_dir,
    pipeline_binding_path,
    pipeline_journal_dir,
    pipeline_journal_path,
    remove_refused_observer_artifacts,
    sanitize_journal_event,
    write_observer_binding,
)
from agents_remember.cli.role_pipeline_journal import (
    now_iso as _now_iso,
)
from agents_remember.cli.role_pipeline_seat import GUIDED_PIPELINE_EXECUTION_KIND
from agents_remember.errors import HostCallFailure, PaseoRuntimeFailure
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.primitives.control_vocabulary import BRIDGE_TIMEOUT
from agents_remember.kernel.primitives.runtime_config import (
    McpRuntimeConfig,
    configured_paseo_runtime,
)
from agents_remember.models.host.port import host_port

OBSERVER_READBACK_TIMEOUT_SECONDS = 6.0
OBSERVER_READBACK_POLL_SECONDS = 0.15
_UNREACHABLE_CODES = frozenset(
    {
        BRIDGE_TIMEOUT,
        "paseo_unreachable",
        "paseo_not_configured",
        "paseo_connect_failed",
        "paseo_daemon_unavailable",
        "paseo_runtime_unavailable",
        "paseo_runtime_missing",
    }
)


@dataclass(frozen=True, slots=True)
class ObserverAttachOutcome:
    """Result of foreground observer attachment or degraded Local headless fallback."""

    attached: bool
    degraded_headless: bool
    execution: dict[str, Any]
    journal_path: Path | None = None
    binding_path: Path | None = None
    opening_event_id: str | None = None
    warning: str | None = None
    preserve_existing_attachment: bool = False


@dataclass(frozen=True, slots=True)
class RepairRoundObserverRequest:
    """Canonical BLOCK round details for repair-round observer re-confirmation."""

    review_round: int
    next_repair_round: int
    findings: tuple[str, ...]
    sender_id: str


def _is_unreachable_paseo_error(error: BaseException) -> bool:
    if isinstance(error, PaseoRuntimeFailure):
        return True
    if isinstance(error, PaseoBridgeFailure):
        return error.code in _UNREACHABLE_CODES or "connect" in str(error).lower()
    return False


def _workspace_payload_from_receipt(receipt: Mapping[str, Any]) -> dict[str, Any]:
    spec = receipt.get("pipelineLaunchSpec")
    if isinstance(spec, Mapping) and isinstance(spec.get("observerWorkspace"), Mapping):
        return dict(spec["observerWorkspace"])
    workspace = receipt.get("workspace")
    folder = str((workspace or {}).get("path") or "") if isinstance(workspace, Mapping) else ""
    if not folder and isinstance(spec, Mapping):
        folder = str(spec.get("worktreeGroup") or "")
    return {"cwd": folder}


def _observer_title_from_receipt(receipt: Mapping[str, Any]) -> str:
    spec = receipt.get("pipelineLaunchSpec")
    if isinstance(spec, Mapping) and isinstance(spec.get("observerTitle"), str):
        return spec["observerTitle"]
    leaf_id = str((spec or {}).get("leafId") or "leaf") if isinstance(spec, Mapping) else "leaf"
    return f"Curator · {leaf_id}"[:200]


def _observer_labels_from_receipt(receipt: Mapping[str, Any]) -> dict[str, str]:
    spec = receipt.get("pipelineLaunchSpec")
    if isinstance(spec, Mapping) and isinstance(spec.get("observerLabels"), Mapping):
        return {str(k): str(v) for k, v in spec["observerLabels"].items()}
    labels = {
        "ar.role": "curator",
        "ar.request-id": str(receipt.get("requestId") or ""),
    }
    selection = receipt.get("selection")
    if isinstance(selection, Mapping):
        for key, label in (
            ("sprintDocumentRef", "ar.sprint-ref"),
            ("masterDocumentRef", "ar.master-ref"),
            ("taskDocumentRef", "ar.task-ref"),
        ):
            ref = selection.get(key)
            if isinstance(ref, Mapping) and ref.get("repository") and ref.get("path"):
                labels[label] = f"{ref['repository']}/{ref['path']}"
    return labels


def _expected_cwd_from_receipt(receipt: Mapping[str, Any]) -> str | None:
    raw = _workspace_payload_from_receipt(receipt).get("cwd")
    return str(raw).strip() if isinstance(raw, str) and raw.strip() else None


def _verify_observer_labels(
    agent: Mapping[str, Any],
    agent_id: str,
    expected_labels: Mapping[str, str],
) -> None:
    if not expected_labels:
        return
    actual_labels = agent.get("labels")
    if not isinstance(actual_labels, Mapping):
        raise ObserverAttachError(
            "observer_label_mismatch",
            f"Observer agent {agent_id} is missing canonical AR labels.",
        )
    for key, value in expected_labels.items():
        if actual_labels.get(key) != value:
            raise ObserverAttachError(
                "observer_label_mismatch",
                f"Observer agent {agent_id} label {key!r}={actual_labels.get(key)!r} "
                f"does not match expected {value!r}.",
            )


def _verify_observer_agent_identity(
    agent: Any,
    *,
    agent_id: str,
    expected_workspace_id: str | None,
    expected_cwd: str | None,
    expected_labels: Mapping[str, str],
) -> tuple[dict[str, Any], str]:
    if not isinstance(agent, dict) or agent.get("id") != agent_id:
        raise ObserverAttachError(
            "observer_invalid_reply",
            f"Paseo returned an invalid observer agent payload for {agent_id}.",
        )
    if agent.get("provider") != CURATOR_OBSERVER_PROVIDER:
        raise ObserverAttachError(
            "observer_provider_mismatch",
            f"Observer agent {agent_id} reported provider {agent.get('provider')!r}, "
            f"expected {CURATOR_OBSERVER_PROVIDER!r}.",
        )
    if agent.get("archivedAt"):
        raise ObserverAttachError(
            "observer_archived", f"Observer agent {agent_id} is already archived on Paseo."
        )
    actual_ws = str(agent.get("workspaceId") or "").strip()
    if not actual_ws or (expected_workspace_id and actual_ws != expected_workspace_id):
        raise ObserverAttachError(
            "observer_workspace_mismatch",
            f"Observer agent {agent_id} reported workspaceId {actual_ws!r}, "
            f"expected {expected_workspace_id!r}.",
        )
    actual_cwd = agent.get("cwd")
    if (
        expected_cwd
        and isinstance(actual_cwd, str)
        and actual_cwd.strip()
        and Path(actual_cwd).resolve() != Path(expected_cwd).resolve()
    ):
        raise ObserverAttachError(
            "observer_cwd_mismatch",
            f"Observer agent {agent_id} reported cwd {actual_cwd!r}, expected {expected_cwd!r}.",
        )
    _verify_observer_labels(agent, agent_id, expected_labels)
    return agent, actual_ws


def _ensure_observer_open_after_resume(
    config: McpRuntimeConfig,
    agent_id: str,
    agent: Mapping[str, Any],
) -> None:
    if agent.get("status") != "closed":
        return
    resume_reply = bridge_call(config, "agent-resume", {"agentId": agent_id})
    resume_info = resume_reply.get("resume")
    resumed_agent = resume_reply.get("agent")
    if not isinstance(resumed_agent, dict):
        resumed_agent = bridge_call(config, "agent-get", {"agentId": agent_id}).get("agent")
    resumed_flag = resume_info.get("resumed") if isinstance(resume_info, Mapping) else True
    if (
        resumed_flag is False
        or not isinstance(resumed_agent, dict)
        or resumed_agent.get("archivedAt")
        or resumed_agent.get("provider") != CURATOR_OBSERVER_PROVIDER
        or resumed_agent.get("status") == "closed"
    ):
        raise ObserverAttachError(
            "observer_resume_failed",
            f"Observer agent {agent_id} did not reopen after agent-resume.",
        )


def _create_or_adopt_observer(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    *,
    workspace_id: str,
) -> tuple[str, str, dict[str, Any], bool]:
    agent_id = str(receipt.get("agentId") or "")
    request_id = str(receipt.get("requestId") or "")
    parent_raw = receipt.get("parentAgentId")
    parent_agent_id = parent_raw if isinstance(parent_raw, str) and parent_raw.strip() else None
    expected_labels = _observer_labels_from_receipt(receipt)
    payload: dict[str, Any] = {
        "agentId": agent_id,
        "idempotencyKey": f"ar-curator-observer:{request_id}",
        "workspaceId": workspace_id,
        "provider": CURATOR_OBSERVER_PROVIDER,
        "title": _observer_title_from_receipt(receipt),
        "labels": expected_labels,
    }
    if parent_agent_id:
        payload["parentAgentId"] = parent_agent_id
    created_on_host = False
    try:
        reply = bridge_call(config, "agent-create", payload)
        created_on_host = True
    except PaseoBridgeFailure as error:
        if parent_agent_id and "parent" in str(error).lower():
            payload.pop("parentAgentId", None)
            reply = bridge_call(config, "agent-create", payload)
            created_on_host = True
        elif error.code == BRIDGE_TIMEOUT:
            reply = bridge_call(config, "agent-get", {"agentId": agent_id})
            if not isinstance(reply.get("agent"), dict):
                raise
            created_on_host = True
        else:
            raise
    server_id = str(reply.get("serverId") or "")
    if not server_id:
        raise ObserverAttachError(
            "observer_invalid_reply",
            f"Paseo returned an invalid observer reply without serverId for {agent_id}.",
        )
    agent, eff_ws = _verify_observer_agent_identity(
        reply.get("agent"),
        agent_id=agent_id,
        expected_workspace_id=workspace_id,
        expected_cwd=_expected_cwd_from_receipt(receipt),
        expected_labels=expected_labels,
    )
    _ensure_observer_open_after_resume(config, agent_id, agent)
    return server_id, eff_ws, agent, created_on_host


def _wait_for_observer_event(
    config: McpRuntimeConfig,
    agent_id: str,
    event_id: str,
    *,
    timeout_seconds: float = OBSERVER_READBACK_TIMEOUT_SECONDS,
) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while True:
        reply = bridge_call(config, "agent-has-event", {"agentId": agent_id, "eventId": event_id})
        if reply.get("present") is True:
            return True
        if reply.get("status") in {"archived", "not-found"}:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(OBSERVER_READBACK_POLL_SECONDS)


def _best_effort_archive(config: McpRuntimeConfig, agent_id: str) -> None:
    with contextlib.suppress(Exception):
        host_port().archive_seat(config, agent_id)


def _degraded_headless_outcome(
    agent_id: str,
    reason: str,
    *,
    journal_path: Path | None = None,
    binding_path: Path | None = None,
    preserve_existing_attachment: bool = False,
) -> ObserverAttachOutcome:
    return ObserverAttachOutcome(
        attached=False,
        degraded_headless=True,
        execution={"kind": GUIDED_PIPELINE_EXECUTION_KIND, "agentId": agent_id},
        journal_path=journal_path,
        binding_path=binding_path,
        warning=(
            f"Paseo observer chat unavailable ({reason}); running Local guided curation "
            "pipeline headless without a Paseo chat seat."
        ),
        preserve_existing_attachment=preserve_existing_attachment,
    )


def _attach_observer_on_host(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    *,
    agent_id: str,
    opening_event_id: str,
) -> tuple[str, str, bool]:
    ws_reply = bridge_call(config, "workspace-open", _workspace_payload_from_receipt(receipt))
    ws_obj = ws_reply.get("workspace")
    workspace_id = str(ws_obj.get("id") or "") if isinstance(ws_obj, Mapping) else ""
    if not workspace_id:
        raise ObserverAttachError(
            "observer_workspace_failed", "Paseo workspace-open returned no workspace id."
        )
    server_id, eff_ws, _agent, created_on_host = _create_or_adopt_observer(
        config, receipt, workspace_id=workspace_id
    )
    if not _wait_for_observer_event(config, agent_id, opening_event_id):
        raise ObserverAttachError(
            "observer_readback_timeout",
            f"Foreground Curator observer {agent_id} did not render opening event "
            f"{opening_event_id} onto Paseo timeline before compute start.",
        )
    return server_id, eff_ws, created_on_host


def _binding_spec_from_receipt(
    receipt: Mapping[str, Any],
    *,
    journal_path: Path,
    receipt_path: Path,
    closed: bool = False,
) -> ObserverBindingSpec:
    raw_spec = receipt.get("pipelineLaunchSpec")
    spec: Mapping[str, Any] = raw_spec if isinstance(raw_spec, Mapping) else {}
    raw_report = receipt.get("report")
    report_obj: Mapping[str, Any] = raw_report if isinstance(raw_report, Mapping) else {}
    raw_model = spec.get("profileModel")
    raw_report_path = report_obj.get("canonicalPath") or report_obj.get("path")
    gen = receipt.get("heldStoreGeneration")
    return ObserverBindingSpec(
        agent_id=str(receipt.get("agentId") or ""),
        request_id=str(receipt.get("requestId") or ""),
        journal_path=journal_path,
        receipt_path=receipt_path,
        leaf_id=str(spec.get("leafId") or "leaf"),
        profile_name=str(receipt.get("pipelineProfile") or spec.get("profileName") or "unknown"),
        profile_model=raw_model if isinstance(raw_model, str) and raw_model else None,
        report_path=raw_report_path
        if isinstance(raw_report_path, str) and raw_report_path
        else None,
        held_store_generation=gen if isinstance(gen, int) else 0,
        closed=closed,
    )


def ensure_pipeline_observer(
    config: McpRuntimeConfig,
    receipt_path: Path,
    receipt: Mapping[str, Any],
    *,
    intake_mode: str = "",
) -> ObserverAttachOutcome:
    """Open and confirm the foreground ``ar-curator-observer`` seat before releasing compute."""
    agent_id = str(receipt.get("agentId") or "")
    request_id = str(receipt.get("requestId") or "")
    raw_spec = receipt.get("pipelineLaunchSpec")
    spec: Mapping[str, Any] = raw_spec if isinstance(raw_spec, Mapping) else {}
    profile_kind = str(spec.get("profileKind") or "")
    profile_name = str(receipt.get("pipelineProfile") or spec.get("profileName") or "unknown")
    leaf_id = str(spec.get("leafId") or "leaf")
    if not agent_id or not request_id:
        raise ObserverAttachError(
            "observer_missing_id", "Pipeline receipt lacks agentId/requestId."
        )
    try:
        runtime = configured_paseo_runtime(config)
    except ValueError as error:
        if profile_kind != "host_seat":
            return _degraded_headless_outcome(agent_id, str(error))
        raise ObserverAttachError("paseo_not_configured", str(error)) from error
    if runtime is None:
        if profile_kind != "host_seat":
            return _degraded_headless_outcome(agent_id, "paseoRuntime is not configured")
        raise ObserverAttachError(
            "paseo_not_configured",
            "Paseo runtime is not configured; cannot open foreground Curator observer seat.",
        )
    journal_path = pipeline_journal_path(agent_id, request_id)
    binding_spec = _binding_spec_from_receipt(
        receipt, journal_path=journal_path, receipt_path=receipt_path, closed=False
    )
    binding_path = write_observer_binding(binding_spec)
    writer = PipelineJournalWriter(
        journal_path,
        request_id,
        agent_id=agent_id,
        default_round=int(receipt.get("repairRound") or 1),
    )
    open_intent_id = uuid.uuid4().hex[:12]
    opening_event_id = writer.append(
        "observer_opening",
        eventId=f"ev-{request_id[:8]}-open-{open_intent_id}",
        openIntentId=open_intent_id,
        leafId=leaf_id,
        profileName=profile_name,
        backendModel=binding_spec.profile_model,
        intakeMode=intake_mode,
        detail=f"Opening foreground Curator pipeline seat for {leaf_id} ({profile_name}).",
    )
    try:
        server_id, eff_ws, _ = _attach_observer_on_host(
            config,
            receipt,
            agent_id=agent_id,
            opening_event_id=opening_event_id,
        )
    except Exception as error:
        _best_effort_archive(config, agent_id)
        remove_refused_observer_artifacts(journal_path, binding_path)
        if profile_kind != "host_seat" and _is_unreachable_paseo_error(error):
            return _degraded_headless_outcome(agent_id, str(error))
        if isinstance(error, ObserverAttachError):
            raise
        raise ObserverAttachError("observer_attach_failed", str(error)) from error
    return ObserverAttachOutcome(
        attached=True,
        degraded_headless=False,
        execution={
            "kind": PASEO_AGENT_KIND,
            "serverId": server_id,
            "workspaceId": eff_ws,
            "agentId": agent_id,
        },
        journal_path=journal_path,
        binding_path=binding_path,
        opening_event_id=opening_event_id,
    )


def commit_observer_attachment_to_receipt(
    config: McpRuntimeConfig,
    receipt_path: Path,
    expected_receipt: Mapping[str, Any],
    outcome: ObserverAttachOutcome,
    *,
    require_starting: bool = True,
) -> dict[str, Any]:
    """Commit observer attachment under receipt lock; rollback observer if leaf closed meanwhile."""
    from agents_remember.cli.role_activity import publish_receipt_role_agent  # noqa: PLC0415
    from agents_remember.cli.role_launch_receipts import (  # noqa: PLC0415
        _leaf_is_closing,
        _write_receipt,
    )
    from agents_remember.cli.role_pipeline_notifications import (  # noqa: PLC0415
        same_live_pipeline_execution,
    )

    with exclusive_file_lock(receipt_path, "role execution receipt"):
        if not receipt_path.is_file():
            latest: dict[str, Any] | None = None
        else:
            latest = json.loads(receipt_path.read_text(encoding="utf-8"))
        valid = (
            isinstance(latest, dict)
            and same_live_pipeline_execution(
                latest, expected_receipt, require_starting=require_starting
            )
            and not _leaf_is_closing(latest)
            and not isinstance(latest.get("retiredBy"), dict)
        )
        if valid and latest is not None:
            apply_observer_outcome_to_receipt(latest, outcome)
            latest["updatedAt"] = _now_iso()
            _write_receipt(receipt_path, latest)
            publish_receipt_role_agent(config, latest)
            return latest
    if outcome.attached:
        _best_effort_archive(config, str(expected_receipt.get("agentId") or ""))
        remove_refused_observer_artifacts(outcome.journal_path, outcome.binding_path)
    raise ObserverAttachError(
        "leaf_closed_during_observer_open",
        "Leaf Curator seat closed, retired, or changed while opening foreground observer.",
    )


def apply_observer_outcome_to_receipt(
    receipt: dict[str, Any], outcome: ObserverAttachOutcome
) -> None:
    """Apply confirmed observer or degraded-headless outcome onto a pipeline receipt."""
    if outcome.journal_path is not None:
        receipt["journalPath"] = outcome.journal_path.resolve().as_posix()
    if outcome.binding_path is not None:
        receipt["observerBindingPath"] = outcome.binding_path.resolve().as_posix()
    if outcome.attached:
        receipt["execution"] = dict(outcome.execution)
        receipt["hostAgentExists"] = True
        receipt["observerProvider"] = CURATOR_OBSERVER_PROVIDER
        receipt["observerAttachedAt"] = _now_iso()
        return
    if not (outcome.preserve_existing_attachment or receipt.get("hostAgentExists") is True):
        receipt["execution"] = dict(outcome.execution)
        receipt["hostAgentExists"] = False
    if outcome.warning:
        existing = str(receipt.get("warning") or "").strip()
        if outcome.warning not in existing:
            receipt["warning"] = (
                f"{existing} {outcome.warning}".strip() if existing else outcome.warning
            )


def _resume_or_reopen_observer_on_host(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    *,
    agent_id: str,
    readiness_id: str,
) -> tuple[str, str]:
    existing_reply = bridge_call(config, "agent-get", {"agentId": agent_id})
    existing_agent = existing_reply.get("agent")
    server_id = str(existing_reply.get("serverId") or "")
    if isinstance(existing_agent, dict):
        execution = receipt.get("execution")
        expected_ws = (
            str(execution.get("workspaceId") or "").strip() or None
            if isinstance(execution, Mapping) and execution.get("kind") == PASEO_AGENT_KIND
            else None
        )
        verified, eff_ws = _verify_observer_agent_identity(
            existing_agent,
            agent_id=agent_id,
            expected_workspace_id=expected_ws,
            expected_cwd=_expected_cwd_from_receipt(receipt),
            expected_labels=_observer_labels_from_receipt(receipt),
        )
        _ensure_observer_open_after_resume(config, agent_id, verified)
    else:
        server_id, eff_ws, _ = _attach_observer_on_host(
            config,
            receipt,
            agent_id=agent_id,
            opening_event_id=readiness_id,
        )
        return server_id, eff_ws
    if not _wait_for_observer_event(config, agent_id, readiness_id):
        raise ObserverAttachError(
            "observer_readback_timeout",
            f"Foreground Curator observer {agent_id} did not render repair-round readiness "
            f"event {readiness_id} before repair spawn.",
        )
    return server_id, eff_ws


@dataclass(frozen=True, slots=True)
class _RepairFallbackContext:
    profile_kind: str
    agent_id: str
    journal_path: Path
    binding_path: Path
    preserve_attached: bool


def _reconfirm_degraded_or_raise(
    ctx: _RepairFallbackContext,
    reason: str,
    error_code: str,
    cause: Exception | None = None,
) -> ObserverAttachOutcome:
    if ctx.profile_kind != "host_seat":
        return _degraded_headless_outcome(
            ctx.agent_id,
            reason,
            journal_path=ctx.journal_path,
            binding_path=ctx.binding_path,
            preserve_existing_attachment=ctx.preserve_attached,
        )
    if isinstance(cause, ObserverAttachError):
        raise cause
    if cause is not None:
        raise ObserverAttachError(error_code, reason) from cause
    raise ObserverAttachError(error_code, reason)


def reconfirm_observer_for_repair_round(
    config: McpRuntimeConfig,
    receipt_path: Path,
    receipt: Mapping[str, Any],
    request: RepairRoundObserverRequest,
) -> ObserverAttachOutcome:
    """Re-confirm or resume the same foreground observer seat before admitting a repair round."""
    agent_id = str(receipt.get("agentId") or "")
    request_id = str(receipt.get("requestId") or "")
    raw_spec = receipt.get("pipelineLaunchSpec")
    spec: Mapping[str, Any] = raw_spec if isinstance(raw_spec, Mapping) else {}
    profile_kind = str(spec.get("profileKind") or "")
    raw_journal = receipt.get("journalPath")
    journal_path = (
        Path(raw_journal)
        if isinstance(raw_journal, str) and raw_journal.strip()
        else pipeline_journal_path(agent_id, request_id)
    )
    binding_path = write_observer_binding(
        _binding_spec_from_receipt(
            receipt, journal_path=journal_path, receipt_path=receipt_path, closed=False
        )
    )
    ctx = _RepairFallbackContext(
        profile_kind=profile_kind,
        agent_id=agent_id,
        journal_path=journal_path,
        binding_path=binding_path,
        preserve_attached=receipt.get("hostAgentExists") is True,
    )
    writer = PipelineJournalWriter(
        journal_path,
        request_id,
        agent_id=agent_id,
        default_round=request.next_repair_round,
    )
    open_intent_id = uuid.uuid4().hex[:12]
    readiness_id = writer.append(
        "message_received",
        eventId=f"ev-{request_id[:8]}-r{request.next_repair_round}-{open_intent_id}",
        openIntentId=open_intent_id,
        round=request.next_repair_round,
        reviewRound=request.review_round,
        senderRole="reviewer",
        senderAgentId=request.sender_id,
        verdict="block",
        findings=list(request.findings),
        detail=(
            f"Reviewer BLOCK round {request.review_round} authenticated "
            f"(findings={', '.join(request.findings)}); preparing repair round "
            f"{request.next_repair_round}."
        ),
    )
    try:
        runtime = configured_paseo_runtime(config)
    except ValueError as error:
        return _reconfirm_degraded_or_raise(ctx, str(error), "paseo_not_configured", error)
    if runtime is None:
        return _reconfirm_degraded_or_raise(
            ctx, "paseoRuntime is not configured", "paseo_not_configured"
        )
    try:
        server_id, eff_ws = _resume_or_reopen_observer_on_host(
            config, receipt, agent_id=agent_id, readiness_id=readiness_id
        )
    except Exception as error:
        if profile_kind != "host_seat" and _is_unreachable_paseo_error(error):
            return _reconfirm_degraded_or_raise(ctx, str(error), "observer_reconfirm_failed", error)
        if isinstance(error, ObserverAttachError):
            raise
        raise ObserverAttachError("observer_reconfirm_failed", str(error)) from error
    return ObserverAttachOutcome(
        attached=True,
        degraded_headless=False,
        execution={
            "kind": PASEO_AGENT_KIND,
            "serverId": server_id,
            "workspaceId": eff_ws,
            "agentId": agent_id,
        },
        journal_path=journal_path,
        binding_path=binding_path,
        opening_event_id=readiness_id,
    )


def preview_outer_observer_debt(
    config: McpRuntimeConfig,
    receipt: Mapping[str, Any],
    *,
    timeout_seconds: float = 10.0,
) -> str | None:
    """Read-only check for an unarchived outer observer seat on Paseo."""
    if receipt.get("hostAgentExists") is not True or receipt.get("outerObserverArchivedAt"):
        return None
    agent_id = str(receipt.get("agentId") or "")
    if not agent_id:
        return None
    try:
        reading = host_port().probe_seat(config, agent_id, timeout_seconds)
    except HostCallFailure as error:
        return f"Foreground Curator observer {agent_id} could not be probed on Paseo: {error}"
    if not reading.reachable:
        return (
            reading.unreachable_reason
            or f"Foreground Curator observer {agent_id} could not be reached on Paseo."
        )
    if reading.found and not reading.archived:
        return f"Foreground Curator observer seat {agent_id} is still live on Paseo."
    return None


def settle_outer_observer_seat(
    config: McpRuntimeConfig,
    receipt_path: Path,
    receipt: Mapping[str, Any],
) -> str | None:
    """Archive the outer foreground observer seat (separately from ``innerSeatIds``).

    Returns ``None`` once the outer observer is confirmed archived/absent (or was never created),
    and marks the binding file closed without deleting the journal. Returns an owed-reason string
    when archive cannot be confirmed.
    """
    if receipt.get("hostAgentExists") is not True or receipt.get("outerObserverArchivedAt"):
        mark_observer_binding_closed(receipt)
        return None
    agent_id = str(receipt.get("agentId") or "")
    if not agent_id:
        return None
    try:
        reply = host_port().archive_seat(config, agent_id)
    except HostCallFailure as error:
        return f"Could not archive foreground Curator observer {agent_id}: {error}"
    if not (reply.archived is True or reply.found is False):
        return (
            f"Foreground Curator observer {agent_id} could not be confirmed archived "
            f"({reply.reason or reply.text})."
        )
    mark_observer_binding_closed(receipt)
    with contextlib.suppress(OSError, ValueError):
        if receipt_path.is_file():
            with exclusive_file_lock(receipt_path, "role execution receipt"):
                latest = json.loads(receipt_path.read_text(encoding="utf-8"))
                if (
                    isinstance(latest, dict)
                    and latest.get("agentId") == agent_id
                    and latest.get("requestId") == receipt.get("requestId")
                ):
                    latest["outerObserverArchivedAt"] = _now_iso()
                    from agents_remember.cli.role_launch_receipts import (  # noqa: PLC0415
                        _write_receipt,
                    )

                    _write_receipt(receipt_path, latest, archive_update=True)
    return None


__all__ = [
    "OBSERVER_BINDING_SCHEMA",
    "ObserverAttachError",
    "ObserverAttachOutcome",
    "ObserverBindingSpec",
    "PipelineJournalWriter",
    "RepairRoundObserverRequest",
    "apply_observer_outcome_to_receipt",
    "ar_state_root",
    "commit_observer_attachment_to_receipt",
    "emit_journal_event_for_receipt",
    "ensure_pipeline_observer",
    "journal_writer_for_receipt",
    "mark_observer_binding_closed",
    "pipeline_binding_dir",
    "pipeline_binding_path",
    "pipeline_journal_dir",
    "pipeline_journal_path",
    "preview_outer_observer_debt",
    "reconfirm_observer_for_repair_round",
    "remove_refused_observer_artifacts",
    "sanitize_journal_event",
    "settle_outer_observer_seat",
    "write_observer_binding",
]
