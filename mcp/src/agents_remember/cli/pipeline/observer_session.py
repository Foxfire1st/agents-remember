"""Foreground Paseo ``ar-curator-observer`` seat attachment and repair-round re-confirmation.

Handles fail-closed foreground observer creation, identity/readback confirmation, repair-round
resumption, and rollback through ``PipelineSeatStore``. Performs zero direct receipt writes.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.cli.paseo_bridge import DAEMON_UNREACHABLE, PaseoBridgeFailure, bridge_call
from agents_remember.cli.paseo_launch import CURATOR_OBSERVER_PROVIDER, PASEO_AGENT_KIND
from agents_remember.cli.pipeline.observer_journal import (
    ObserverAttachError,
    PipelineJournalWriter,
    binding_spec_from_receipt,
    pipeline_journal_path,
    remove_refused_observer_artifacts,
    write_observer_binding,
)
from agents_remember.cli.pipeline.observer_settlement import (
    ObserverRollbackRequest,
    rollback_or_mark_uncertain,
)
from agents_remember.cli.pipeline.seat_store import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    ObserverState,
    PipelineSeatStore,
    SeatIdentityGuard,
    nonblank_str,
    now_iso,
)
from agents_remember.errors import PaseoRuntimeFailure
from agents_remember.kernel.primitives.control_vocabulary import (
    BRIDGE_TIMEOUT,
    BRIDGE_UNAVAILABLE,
    HOST_NOT_CONFIGURED,
)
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
        BRIDGE_UNAVAILABLE,
        DAEMON_UNREACHABLE,
        HOST_NOT_CONFIGURED,
        "paseo_unreachable",
        "paseo_not_configured",
        "paseo_connect_failed",
        "paseo_daemon_unavailable",
        "paseo_runtime_unavailable",
        "paseo_runtime_missing",
    }
)
_UNREACHABLE_PHRASES = (
    "cannot be reached",
    "connection refused",
    "econnrefused",
    "failed to connect",
    "unable to connect",
)


def _posix_or(path: Path | None, fallback: str | None = None) -> str | None:
    return path.resolve().as_posix() if path else fallback


@dataclass(frozen=True, slots=True)
class ObserverAttachOutcome:
    """Result of foreground observer attachment, uncertain create, or degraded headless mode."""

    attached: bool
    degraded_headless: bool
    execution: dict[str, Any]
    journal_path: Path | None = None
    binding_path: Path | None = None
    opening_event_id: str | None = None
    warning: str | None = None
    preserve_existing_attachment: bool = False
    create_uncertain: bool = False
    attempt_id: str | None = None


@dataclass(frozen=True, slots=True)
class RepairRoundObserverRequest:
    """Canonical BLOCK round details for repair-round observer re-confirmation."""

    review_round: int
    next_repair_round: int
    findings: tuple[str, ...]
    sender_id: str


@dataclass(frozen=True, slots=True)
class _AttachAttempt:
    profile_kind: str
    agent_id: str
    attempt_id: str | None = None
    journal_path: Path | None = None
    binding_path: Path | None = None
    preserve_attached: bool = False

    def uncertain_state(self) -> ObserverState:
        return ObserverState(
            "create_uncertain",
            self.attempt_id,
            _posix_or(self.journal_path),
            _posix_or(self.binding_path),
        )


def _spec_map(receipt: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = receipt.get("pipelineLaunchSpec")
    return raw if isinstance(raw, Mapping) else {}


def _is_unreachable_paseo_error(error: BaseException) -> bool:
    if isinstance(error, PaseoRuntimeFailure):
        return True
    if not isinstance(error, PaseoBridgeFailure):
        return False
    lowered = str(error).lower()
    return error.code in _UNREACHABLE_CODES or any(p in lowered for p in _UNREACHABLE_PHRASES)


def _wrap_post_create_error(
    error: Exception, *, created: bool, default_code: str
) -> ObserverAttachError:
    if isinstance(error, ObserverAttachError):
        return ObserverAttachError(error.code, str(error), create_uncertain=created)
    code = error.code if isinstance(error, PaseoBridgeFailure) else default_code
    return ObserverAttachError(code, str(error), create_uncertain=created)


def _workspace_payload(receipt: Mapping[str, Any]) -> dict[str, Any]:
    spec = _spec_map(receipt)
    if isinstance(spec.get("observerWorkspace"), Mapping):
        return dict(spec["observerWorkspace"])
    ws = receipt.get("workspace")
    folder = str((ws or {}).get("path") or "") if isinstance(ws, Mapping) else ""
    return {"cwd": folder or str(spec.get("worktreeGroup") or "")}


def _observer_labels(receipt: Mapping[str, Any]) -> dict[str, str]:
    spec = _spec_map(receipt)
    if isinstance(spec.get("observerLabels"), Mapping):
        return {str(k): str(v) for k, v in spec["observerLabels"].items()}
    labels = {"ar.role": "curator", "ar.request-id": str(receipt.get("requestId") or "")}
    sel = receipt.get("selection")
    pairs = (
        ("sprintDocumentRef", "ar.sprint-ref"),
        ("masterDocumentRef", "ar.master-ref"),
        ("taskDocumentRef", "ar.task-ref"),
    )
    if isinstance(sel, Mapping):
        for key, label in pairs:
            ref = sel.get(key)
            if isinstance(ref, Mapping) and ref.get("repository") and ref.get("path"):
                labels[label] = f"{ref['repository']}/{ref['path']}"
    return labels


def _verify_observer_agent_identity(
    agent: Mapping[str, Any] | None,
    *,
    agent_id: str,
    expected_workspace_id: str | None,
    expected_cwd: str | None,
    expected_labels: Mapping[str, str],
) -> tuple[dict[str, Any], str]:
    if not isinstance(agent, Mapping) or agent.get("id") != agent_id:
        raise ObserverAttachError("observer_invalid_reply", f"Invalid payload for {agent_id}.")
    ws = nonblank_str(agent.get("workspaceId")) or ""
    cwd, labels = nonblank_str(agent.get("cwd")), agent.get("labels")
    cwd_bad = bool(expected_cwd and cwd and Path(cwd).resolve() != Path(expected_cwd).resolve())
    lbl_bad = bool(
        expected_labels
        and (
            not isinstance(labels, Mapping)
            or any(labels.get(k) != v for k, v in expected_labels.items())
        )
    )
    ws_bad = not ws or bool(expected_workspace_id and ws != expected_workspace_id)
    checks = (
        (agent.get("provider") != CURATOR_OBSERVER_PROVIDER, "observer_provider_mismatch"),
        (bool(agent.get("archivedAt")), "observer_archived"),
        (ws_bad, "observer_workspace_mismatch"),
        (cwd_bad, "observer_cwd_mismatch"),
        (lbl_bad, "observer_label_mismatch"),
    )
    for failed, code in checks:
        if failed:
            raise ObserverAttachError(code, f"Observer {agent_id} failed {code}.")
    return dict(agent), ws


def _ensure_observer_open_after_resume(
    config: McpRuntimeConfig, agent_id: str, agent: Mapping[str, Any]
) -> None:
    if agent.get("status") != "closed":
        return
    reply = bridge_call(config, "agent-resume", {"agentId": agent_id})
    info, resumed = reply.get("resume"), reply.get("agent")
    if not isinstance(resumed, dict):
        resumed = bridge_call(config, "agent-get", {"agentId": agent_id}).get("agent")
    if (
        (isinstance(info, Mapping) and info.get("resumed") is False)
        or not isinstance(resumed, dict)
        or resumed.get("archivedAt")
        or resumed.get("provider") != CURATOR_OBSERVER_PROVIDER
        or resumed.get("status") == "closed"
    ):
        raise ObserverAttachError("observer_resume_failed", f"Observer {agent_id} did not reopen.")


def _create_observer_bridge_call(
    config: McpRuntimeConfig, agent_id: str, payload: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    try:
        return bridge_call(config, "agent-create", payload), True
    except PaseoBridgeFailure as error:
        if payload.get("parentAgentId") and "parent" in str(error).lower():
            payload.pop("parentAgentId", None)
            try:
                return bridge_call(config, "agent-create", payload), True
            except PaseoBridgeFailure as retry_err:
                error = retry_err
        if error.code != BRIDGE_TIMEOUT:
            raise
        try:
            reply = bridge_call(config, "agent-get", {"agentId": agent_id})
        except Exception as get_err:
            msg = f"Observer create timeout/lookup failed: {get_err}"
            raise ObserverAttachError(
                "observer_create_uncertain", msg, create_uncertain=True
            ) from get_err
        if not isinstance(reply.get("agent"), dict):
            msg = f"Observer creation timed out for {agent_id} without host confirmation."
            raise ObserverAttachError(
                "observer_create_uncertain", msg, create_uncertain=True
            ) from error
        return reply, True


def _create_or_adopt_observer(
    config: McpRuntimeConfig, receipt: Mapping[str, Any], *, workspace_id: str
) -> tuple[str, str, dict[str, Any], bool]:
    agent_id, request_id = str(receipt.get("agentId") or ""), str(receipt.get("requestId") or "")
    spec, labels = _spec_map(receipt), _observer_labels(receipt)
    title = (
        nonblank_str(spec.get("observerTitle")) or f"Curator · {spec.get('leafId') or 'leaf'}"[:200]
    )
    parent_id = nonblank_str(receipt.get("parentAgentId"))
    payload: dict[str, Any] = {
        "agentId": agent_id,
        "idempotencyKey": f"ar-curator-observer:{request_id}",
        "workspaceId": workspace_id,
        "provider": CURATOR_OBSERVER_PROVIDER,
        "title": title,
        "labels": labels,
        **({"parentAgentId": parent_id} if parent_id else {}),
    }
    reply, attempted = _create_observer_bridge_call(config, agent_id, payload)
    server_id = str(reply.get("serverId") or "")
    if not server_id:
        msg = f"Observer reply lacked serverId for {agent_id}."
        raise ObserverAttachError("observer_invalid_reply", msg, create_uncertain=attempted)
    try:
        raw_agent = reply.get("agent")
        agent, eff_ws = _verify_observer_agent_identity(
            raw_agent if isinstance(raw_agent, Mapping) else None,
            agent_id=agent_id,
            expected_workspace_id=workspace_id,
            expected_cwd=nonblank_str(_workspace_payload(receipt).get("cwd")),
            expected_labels=labels,
        )
        _ensure_observer_open_after_resume(config, agent_id, agent)
    except Exception as err:
        raise _wrap_post_create_error(
            err, created=attempted, default_code="observer_resume_failed"
        ) from err
    return server_id, eff_ws, agent, attempted


def _wait_for_observer_event(
    config: McpRuntimeConfig, agent_id: str, event_id: str, *, timeout_seconds: float | None = None
) -> bool:
    deadline = time.monotonic() + (
        OBSERVER_READBACK_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    )
    while True:
        reply = bridge_call(config, "agent-has-event", {"agentId": agent_id, "eventId": event_id})
        if reply.get("present") is True:
            return True
        if reply.get("status") in {"archived", "not-found"} or time.monotonic() >= deadline:
            return False
        time.sleep(OBSERVER_READBACK_POLL_SECONDS)


def _degraded_headless_outcome(
    attempt: _AttachAttempt, reason: str, *, create_uncertain: bool = False
) -> ObserverAttachOutcome:
    warning = f"Paseo observer chat unavailable ({reason}); running Local guided curation pipeline headless."
    return ObserverAttachOutcome(
        False,
        True,
        {"kind": GUIDED_PIPELINE_EXECUTION_KIND, "agentId": attempt.agent_id},
        attempt.journal_path,
        attempt.binding_path,
        warning=warning,
        preserve_existing_attachment=attempt.preserve_attached,
        create_uncertain=create_uncertain,
        attempt_id=attempt.attempt_id if create_uncertain else None,
    )


def _attached_outcome(
    server_id: str, eff_ws: str, attempt: _AttachAttempt, event_id: str
) -> ObserverAttachOutcome:
    return ObserverAttachOutcome(
        True,
        False,
        {
            "kind": PASEO_AGENT_KIND,
            "serverId": server_id,
            "workspaceId": eff_ws,
            "agentId": attempt.agent_id,
        },
        attempt.journal_path,
        attempt.binding_path,
        event_id,
        attempt_id=attempt.attempt_id,
    )


def _check_runtime_or_degrade(
    config: McpRuntimeConfig, attempt: _AttachAttempt
) -> ObserverAttachOutcome | None:
    reason: str | None = None
    try:
        if configured_paseo_runtime(config) is None:
            reason = "paseoRuntime is not configured"
    except ValueError as error:
        reason = str(error)
    if reason is None:
        return None
    if attempt.profile_kind != "host_seat":
        return _degraded_headless_outcome(attempt, reason)
    raise ObserverAttachError("paseo_not_configured", reason)


def _attach_observer_on_host(
    config: McpRuntimeConfig, receipt: Mapping[str, Any], *, agent_id: str, opening_event_id: str
) -> tuple[str, str, bool]:
    ws_obj = bridge_call(config, "workspace-open", _workspace_payload(receipt)).get("workspace")
    workspace_id = str(ws_obj.get("id") or "") if isinstance(ws_obj, Mapping) else ""
    if not workspace_id:
        raise ObserverAttachError(
            "observer_workspace_failed", "Paseo workspace-open returned no workspace id."
        )
    server_id, eff_ws, _, created = _create_or_adopt_observer(
        config, receipt, workspace_id=workspace_id
    )
    try:
        present = _wait_for_observer_event(config, agent_id, opening_event_id)
    except Exception as err:
        raise _wrap_post_create_error(
            err, created=created, default_code="observer_readback_failed"
        ) from err
    if not present:
        raise ObserverAttachError(
            "observer_readback_timeout",
            f"Observer {agent_id} did not render opening event {opening_event_id} before compute start.",
            create_uncertain=created,
        )
    return server_id, eff_ws, created


def _handle_observer_attach_failure(
    config: McpRuntimeConfig,
    receipt_path: Path,
    receipt: Mapping[str, Any],
    error: Exception,
    attempt: _AttachAttempt,
) -> ObserverAttachOutcome:
    return _resolve_attach_error(config, (receipt_path, receipt, attempt, False), error)


def _resolve_attach_error(
    config: McpRuntimeConfig,
    ctx: tuple[Path, Mapping[str, Any], _AttachAttempt, bool],
    error: Exception,
) -> ObserverAttachOutcome:
    receipt_path, receipt, attempt, is_repair = ctx
    uncertain = isinstance(error, ObserverAttachError) and error.create_uncertain
    if uncertain:
        req = ObserverRollbackRequest(
            receipt_path, receipt, attempt.uncertain_state(), allow_closing=True
        )
        still_uncertain = not rollback_or_mark_uncertain(config, req, host=host_port())
    else:
        still_uncertain = False
        if not is_repair:
            remove_refused_observer_artifacts(attempt.journal_path, attempt.binding_path)
    if attempt.profile_kind != "host_seat" and not uncertain and _is_unreachable_paseo_error(error):
        target = attempt if is_repair else _AttachAttempt(attempt.profile_kind, attempt.agent_id)
        return _degraded_headless_outcome(target, str(error))
    if isinstance(error, ObserverAttachError):
        aid = attempt.attempt_id if still_uncertain else None
        raise ObserverAttachError(
            error.code, str(error), create_uncertain=still_uncertain, attempt_id=aid
        ) from error
    code = "observer_reconfirm_failed" if is_repair else "observer_attach_failed"
    raise ObserverAttachError(code, str(error)) from error


def _prepare_attempt_writer(
    receipt_path: Path, receipt: Mapping[str, Any], *, round_num: int, reuse_existing_journal: bool
) -> tuple[_AttachAttempt, PipelineJournalWriter]:
    agent_id, request_id = str(receipt.get("agentId") or ""), str(receipt.get("requestId") or "")
    raw_j = (
        (receipt.get("observerJournalPath") or receipt.get("journalPath"))
        if reuse_existing_journal
        else None
    )
    jpath = (
        Path(raw_j)
        if isinstance(raw_j, str) and raw_j.strip()
        else pipeline_journal_path(agent_id, request_id)
    )
    spec = binding_spec_from_receipt(receipt, journal_path=jpath, receipt_path=receipt_path)
    bpath = write_observer_binding(spec)
    preserve = reuse_existing_journal and ObserverState.from_receipt(receipt).status in {
        "attached",
        "create_uncertain",
    }
    attempt = _AttachAttempt(
        str(_spec_map(receipt).get("profileKind") or ""),
        agent_id,
        uuid.uuid4().hex[:12],
        jpath,
        bpath,
        preserve,
    )
    return attempt, PipelineJournalWriter(
        jpath, request_id, agent_id=agent_id, default_round=round_num
    )


def ensure_pipeline_observer(
    config: McpRuntimeConfig,
    receipt_path: Path,
    receipt: Mapping[str, Any],
    *,
    intake_mode: str = "",
) -> ObserverAttachOutcome:
    """Open and confirm the foreground ``ar-curator-observer`` seat before releasing compute."""
    agent_id, request_id = str(receipt.get("agentId") or ""), str(receipt.get("requestId") or "")
    if not agent_id or not request_id:
        raise ObserverAttachError(
            "observer_missing_id", "Pipeline receipt lacks agentId/requestId."
        )
    base_attempt = _AttachAttempt(str(_spec_map(receipt).get("profileKind") or ""), agent_id)
    if (degraded := _check_runtime_or_degrade(config, base_attempt)) is not None:
        return degraded
    rnum = int(receipt.get("repairRound") or 1)
    attempt, writer = _prepare_attempt_writer(
        receipt_path, receipt, round_num=rnum, reuse_existing_journal=False
    )
    spec = binding_spec_from_receipt(receipt, journal_path=writer.path, receipt_path=receipt_path)
    event_id = writer.append(
        "observer_opening",
        eventId=f"ev-{request_id[:8]}-open-{attempt.attempt_id}",
        openIntentId=attempt.attempt_id,
        leafId=spec.leaf_id,
        profileName=spec.profile_name,
        backendModel=spec.profile_model,
        intakeMode=intake_mode,
        detail=f"Opening foreground Curator pipeline seat for {spec.leaf_id} ({spec.profile_name}).",
    )
    try:
        server_id, eff_ws, _ = _attach_observer_on_host(
            config, receipt, agent_id=agent_id, opening_event_id=event_id
        )
    except Exception as error:
        return _handle_observer_attach_failure(config, receipt_path, receipt, error, attempt)
    return _attached_outcome(server_id, eff_ws, attempt, event_id)


def apply_observer_outcome_to_receipt(
    receipt: dict[str, Any], outcome: ObserverAttachOutcome
) -> None:
    """Apply confirmed observer, uncertain create, or degraded-headless outcome via ``ObserverState``."""
    existing = ObserverState.from_receipt(receipt)
    jpath, bpath = (
        _posix_or(outcome.journal_path, existing.journal_path),
        _posix_or(outcome.binding_path, existing.binding_path),
    )
    if outcome.attached:
        ObserverState(
            "attached", outcome.attempt_id or existing.attempt_id, jpath, bpath
        ).apply_to_receipt(receipt, execution=outcome.execution)
        receipt.update(observerProvider=CURATOR_OBSERVER_PROVIDER, observerAttachedAt=now_iso())
        return
    if outcome.create_uncertain:
        state = ObserverState(
            "create_uncertain", outcome.attempt_id or existing.attempt_id, jpath, bpath
        )
        exec_arg: Mapping[str, Any] | None = outcome.execution
    elif outcome.preserve_existing_attachment or existing.status in {
        "attached",
        "create_uncertain",
    }:
        state, exec_arg = (
            ObserverState(existing.status, existing.attempt_id, jpath, bpath, existing.archived_at),
            None,
        )
    else:
        state, exec_arg = (
            ObserverState("unattached", outcome.attempt_id, jpath, bpath),
            outcome.execution,
        )
    state.apply_to_receipt(receipt, execution=exec_arg)
    if outcome.warning:
        prior = str(receipt.get("warning") or "").strip()
        if outcome.warning not in prior:
            receipt["warning"] = f"{prior} {outcome.warning}".strip() if prior else outcome.warning


def commit_observer_attachment_to_receipt(
    config: McpRuntimeConfig,
    receipt_path: Path,
    expected_receipt: Mapping[str, Any],
    outcome: ObserverAttachOutcome,
    *,
    require_starting: bool = True,
) -> dict[str, Any]:
    """Commit observer attachment via ``PipelineSeatStore``; rollback if seat closed meanwhile."""
    from agents_remember.cli.role_activity import publish_receipt_role_agent  # noqa: PLC0415

    guard = SeatIdentityGuard.from_receipt(
        expected_receipt,
        expected_statuses=("starting",) if require_starting else None,
        check_repair_round=True,
        require_no_process=require_starting,
        check_process=not require_starting,
        require_guided_pipeline=False,
    )
    res = PipelineSeatStore.transition(
        receipt_path, guard, lambda cur: (apply_observer_outcome_to_receipt(cur, outcome), cur)[1]
    )
    if res.committed and res.receipt is not None:
        publish_receipt_role_agent(config, res.receipt)
        return res.receipt
    if outcome.attached:
        state = ObserverState(
            "create_uncertain",
            outcome.attempt_id,
            _posix_or(outcome.journal_path),
            _posix_or(outcome.binding_path),
        )
        req = ObserverRollbackRequest(receipt_path, expected_receipt, state, allow_closing=True)
        rollback_or_mark_uncertain(config, req, host=host_port())
    raise ObserverAttachError(
        "leaf_closed_during_observer_open",
        "Leaf Curator seat closed, retired, or changed while opening foreground observer.",
    )


def _resume_or_reopen_observer_on_host(
    config: McpRuntimeConfig, receipt: Mapping[str, Any], *, agent_id: str, readiness_id: str
) -> tuple[str, str]:
    existing_reply = bridge_call(config, "agent-get", {"agentId": agent_id})
    existing_agent = existing_reply.get("agent")
    if not isinstance(existing_agent, dict):
        sid, eff_ws, _ = _attach_observer_on_host(
            config, receipt, agent_id=agent_id, opening_event_id=readiness_id
        )
        return sid, eff_ws
    execution = receipt.get("execution")
    exp_ws = (
        nonblank_str(execution.get("workspaceId"))
        if isinstance(execution, Mapping) and execution.get("kind") == PASEO_AGENT_KIND
        else None
    )
    verified, eff_ws = _verify_observer_agent_identity(
        existing_agent,
        agent_id=agent_id,
        expected_workspace_id=exp_ws,
        expected_cwd=nonblank_str(_workspace_payload(receipt).get("cwd")),
        expected_labels=_observer_labels(receipt),
    )
    _ensure_observer_open_after_resume(config, agent_id, verified)
    if not _wait_for_observer_event(config, agent_id, readiness_id):
        msg = f"Observer {agent_id} did not render readiness event {readiness_id} before repair spawn."
        raise ObserverAttachError("observer_readback_timeout", msg)
    return str(existing_reply.get("serverId") or ""), eff_ws


def reconfirm_observer_for_repair_round(
    config: McpRuntimeConfig,
    receipt_path: Path,
    receipt: Mapping[str, Any],
    request: RepairRoundObserverRequest,
) -> ObserverAttachOutcome:
    """Re-confirm or resume the same foreground observer seat before admitting a repair round."""
    agent_id, request_id = str(receipt.get("agentId") or ""), str(receipt.get("requestId") or "")
    attempt, writer = _prepare_attempt_writer(
        receipt_path, receipt, round_num=request.next_repair_round, reuse_existing_journal=True
    )
    findings_text = ", ".join(request.findings)
    readiness_id = writer.append(
        "message_received",
        eventId=f"ev-{request_id[:8]}-r{request.next_repair_round}-{attempt.attempt_id}",
        openIntentId=attempt.attempt_id,
        round=request.next_repair_round,
        reviewRound=request.review_round,
        senderRole="reviewer",
        senderAgentId=request.sender_id,
        verdict="block",
        findings=list(request.findings),
        detail=f"Reviewer BLOCK round {request.review_round} authenticated (findings={findings_text}); preparing repair round {request.next_repair_round}.",
    )
    if (degraded := _check_runtime_or_degrade(config, attempt)) is not None:
        return degraded
    try:
        server_id, eff_ws = _resume_or_reopen_observer_on_host(
            config, receipt, agent_id=agent_id, readiness_id=readiness_id
        )
    except Exception as error:
        return _resolve_attach_error(config, (receipt_path, receipt, attempt, True), error)
    return _attached_outcome(server_id, eff_ws, attempt, readiness_id)
