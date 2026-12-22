"""Durable request-addressed execution receipts and public projections.

Receipts of this line live under ``paseo-native-executions`` and carry this line's schema name;
nothing here reads a receipt directory of the line this build was copied from.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from agents_remember.application.role_launch_context import (
    selection_binding,
)
from agents_remember.cli import role_receipt_files
from agents_remember.cli.investigator_receipts import (
    investigator_receipt_path,
    investigator_receipts,
    matches_selection,
)
from agents_remember.cli.message_binding_files import (
    message_binding_projection_bytes,
    message_binding_projection_matches,
)
from agents_remember.cli.role_activity import publish_receipt_role_agent
from agents_remember.cli.role_deferred_held import (
    apply_leaf_closing as _apply_leaf_closing,
)
from agents_remember.cli.role_deferred_held import (
    apply_leaf_holder as _apply_leaf_holder_fields,
)
from agents_remember.cli.role_deferred_held import (
    defer_held_launch as _defer_held_launch,
)
from agents_remember.cli.role_deferred_held import (
    is_deferred_held_receipt as is_deferred_held_receipt,  # noqa: PLC0414 - receipt caller surface
)
from agents_remember.cli.role_deferred_held import (
    public_instruction_fields as _public_instruction_fields,
)
from agents_remember.cli.role_deferred_held import (
    retried_outcome_agent_id as _retried_outcome_agent_id,
)
from agents_remember.cli.role_handover_restore import HandoverFileRefusal, restore_launch_files
from agents_remember.cli.role_held_migration import (
    PendingRetryOverwriteError,
    finish_migration_post_work,
    record_pending_retry_agent,
)
from agents_remember.cli.role_held_reconcile import reconcile_pending_ordinary_retry
from agents_remember.cli.role_held_store import (
    PENDING_RETRY_AGENT_ID,
    HeldSeatClosed,
    MigrationPostWork,
    held_seat_ref,
    preserve_held_closure,
    receipt_generation,
    settle_held_store,
)
from agents_remember.cli.role_instruction_details import validate_instruction_detail_artifacts
from agents_remember.cli.role_launch_choices import (
    observe_launch_choices as _observe_launch_choices,
)
from agents_remember.cli.role_launch_confirmation import (
    BINDING_CONFIRMATION_FAILED_CODE,
    run_confirmed_launch,
)
from agents_remember.cli.role_launch_digest import digest
from agents_remember.cli.role_launch_outcome import publish_launch_outcome
from agents_remember.cli.role_launch_request_digest import (
    request_digest as _request_digest,  # noqa: F401
)
from agents_remember.cli.role_launch_second_copy import (  # noqa: F401
    SECOND_COPY_WARNING,
    second_copy_loaded,
    second_copy_warning,
)
from agents_remember.cli.role_receipt_files import (
    RECEIPT_SCHEMA as RECEIPT_SCHEMA,  # noqa: PLC0414 - receipt caller surface
)
from agents_remember.cli.role_receipt_files import (
    _archive_receipt as _archive_receipt,  # noqa: PLC0414 - receipt caller surface
)
from agents_remember.cli.role_receipt_files import (
    _create_receipt as _create_receipt,  # noqa: PLC0414 - receipt caller surface
)
from agents_remember.cli.role_receipt_files import (
    _leaf_before_create,
    _predecessor_held_ref,
    _require_live_launch_scope,
)
from agents_remember.cli.role_receipt_files import (
    _now_iso as _now_iso,  # noqa: PLC0414 - receipt caller surface
)
from agents_remember.cli.role_receipt_files import (
    _read_receipt as _read_receipt,  # noqa: PLC0414 - receipt caller surface
)
from agents_remember.cli.role_receipt_files import (
    read_enumerated_receipt as read_enumerated_receipt,  # noqa: PLC0414 - receipt caller surface
)
from agents_remember.cli.role_receipt_listing import taskless_execution_receipts
from agents_remember.cli.role_retirement_receipt import (
    finish_replacing_predecessor,
    preserve_retirement,
    replacement_request_of,
)
from agents_remember.cli.role_step_up_decisions import record_step_up
from agents_remember.controlplane.held_store_discovery import (
    receipt_holder,
    taskless_session_directory,
)
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import host_port
from agents_remember.models.role_identity import LEAF_ROLES, TASKLESS_ROLES, canonical_role
from agents_remember.models.role_launch import LaunchExecutionPolicy, LaunchOutcome
from agents_remember.models.role_launcher import (
    RoleDispatchRequest,
    RoleResultRequest,
    RoleSelection,
)
from agents_remember.tasks.document_refs import TaskDocumentTopology
from agents_remember.worktrees.role_reports import (
    LEGACY_ROLE_REPORT_ALIAS,
    collect_execution_reports,
)

__all__ = [
    "RECEIPT_SCHEMA",
    "_archive_receipt",
    "_create_receipt",
    "_now_iso",
    "_read_receipt",
    "is_deferred_held_receipt",
    "read_enumerated_receipt",
]

# The link in a leaf's enclosure group folder through which its agents reach the task's reports.
REPORT_ACCESS_LINK = LEGACY_ROLE_REPORT_ALIAS


@dataclass(frozen=True, slots=True)
class _TasklessLegacyReceiptMove:
    source: Path
    target: Path
    receipt: dict[str, Any]


def _execute_prepared_launch(
    config: McpRuntimeConfig,
    path: Path,
    receipt: dict[str, Any],
) -> JSONResponse:
    """Run the receipt's saved launch call and write what the runtime answered.

    The receipt already names the agent id, so running the same call again reaches the same agent.
    """

    with exclusive_file_lock(path, "role execution receipt"):
        current = _same_request_receipt(path, receipt)
        closing = _leaf_is_closing(current)
    if closing:
        return _refuse_closing_launch(config, path, current)
    _require_live_launch_scope(current)
    record_step_up(config, current)
    with exclusive_file_lock(path, "role execution receipt"):
        current = _same_request_receipt(path, current)
        launch_call = None if _leaf_is_closing(current) else _prepare_saved_launch(path, current)
    if launch_call is None:
        return _refuse_closing_launch(config, path, current)
    reconciled = reconcile_pending_ordinary_retry(config, path, current, launch_call)
    if reconciled is not None:
        return reconciled
    return _run_prepared_launch(config, path, current, launch_call)


def _prepare_saved_launch(path: Path, current: dict[str, Any]) -> dict[str, Any]:
    """Restore the handover while this discoverable receipt holds its archive fence."""
    _require_live_launch_scope(current)
    launch_call = current.get("replayRequest")
    if not isinstance(launch_call, dict):
        raise HTTPException(
            status_code=409,
            detail="The unresolved launch has no saved launch call; reconcile the Paseo runtime before retrying.",
        )
    # A receipt that carries the complete hand-over must be restored through it even when its
    # sibling text reference is missing or mistyped: absence of the pair is the legacy case, not
    # damage to one of its references.
    if isinstance(current.get("handoverArtifact"), dict) or "handoverFile" in current:
        try:
            _restore_launch_handover(path, current, launch_call)
        except HandoverFileRefusal as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
    return launch_call


def _refused_retry_overwrite(
    config: McpRuntimeConfig, error: PendingRetryOverwriteError
) -> LaunchOutcome:
    existing_retry = error.existing_retry_id
    lost_id: str | None = None
    archived_ids: list[str] = []
    if existing_retry:
        reading = host_port().read_seat(config, existing_retry)
        if reading.reachable and (reading.archived or not reading.found):
            archived_ids.append(existing_retry)
        else:
            lost_id = existing_retry
    return LaunchOutcome(
        kind="refused",
        code=BINDING_CONFIRMATION_FAILED_CODE,
        message=str(error),
        lost_agent_id=lost_id,
        binding_confirmation=(
            {"status": "failed", "retried": True, "archivedAgentIds": archived_ids}
            if archived_ids
            else None
        ),
    )


def _execute_confirmed_launch(
    config: McpRuntimeConfig, path: Path, current: dict[str, Any], launch_call: dict[str, Any]
) -> LaunchOutcome:
    seat_ref = held_seat_ref(path, current)

    def _on_retry_agent(agent_id: str) -> None:
        record_pending_retry_agent(seat_ref, agent_id)
        publish_receipt_role_agent(config, {**current, "agentId": agent_id})

    policy = LaunchExecutionPolicy(on_retry_agent=_on_retry_agent)
    try:
        return run_confirmed_launch(
            config,
            launch_call,
            guard=(
                (lambda: _leaf_before_create(path, current))
                if current.get("role") in LEAF_ROLES
                else None
            ),
            execution=policy,
        )
    except PendingRetryOverwriteError as error:
        return _refused_retry_overwrite(config, error)


def _run_prepared_launch(
    config: McpRuntimeConfig, path: Path, current: dict[str, Any], launch_call: dict[str, Any]
) -> JSONResponse:
    predecessor = current.get("predecessorReports")
    if isinstance(predecessor, dict):
        collect_execution_reports(predecessor)
    # Liveness depends on receipts; import its boundary guard only for execution.
    from agents_remember.cli.role_launch_liveness import (  # noqa: PLC0415
        require_step_up_archive_idle,
    )

    require_step_up_archive_idle(config, current, launch_call)
    prior = _predecessor_held_ref(path, current, launch_call)
    agent_call = launch_call.get("agent")
    if current.get("heldSeat") is True and (
        not isinstance(agent_call, dict) or "prompt" not in agent_call
    ):
        return _defer_held_launch(config, path, current, launch_call, prior)
    publish_receipt_role_agent(config, current)
    outcome = _execute_confirmed_launch(config, path, current, launch_call)
    post_work: list[MigrationPostWork] = []
    response: JSONResponse | None = None
    with exclusive_file_lock(path, "role execution receipt"):
        current = _same_request_receipt(path, current)
        settled = finish_replacing_predecessor(path, current, launch_call, outcome)
        if prior is not None and settled.predecessor_settled:
            settle_held_store(prior, host_state="archived")
        if not _leaf_is_closing(current):
            response = publish_launch_outcome(
                path, current, launch_call, settled, post_work=post_work
            )
            record_step_up(config, current)
        elif outcome.kind == "created":
            current.update(execution=outcome.execution, agent=outcome.applied, hostAgentExists=True)
            _observe_launch_choices(current, outcome.applied)
            _write_receipt(path, current)
        elif outcome.lost_agent_id:
            current["hostAgentExists"] = True
            _write_receipt(path, current)
    if response is not None:
        for work in post_work:
            finish_migration_post_work(config, work)
        return response
    pending_retry = current.get(PENDING_RETRY_AGENT_ID)
    return _refuse_closing_launch(
        config,
        path,
        current,
        creation_returned=outcome.kind == "created",
        retried_agent_id=_retried_outcome_agent_id(outcome, current)
        or (pending_retry if isinstance(pending_retry, str) else None),
    )


def _restore_launch_handover(
    path: Path, current: dict[str, Any], launch_call: dict[str, Any]
) -> None:
    """Restore the handover files the first message names before creating the agent.

    A held seat has no first message yet: its stored opening handover stands in. A launch of
    this leaf names two files, and both are checked before either is written, so a refusal leaves
    them as they are. A receipt from a start before this leaf has no
    ``handoverFile`` and is restored by today's rules alone. Every refusal is a ``ValueError``:
    the held-seat opener converts it into a plain cannot-open answer.
    """

    artifact = current.get("handoverArtifact")
    if not isinstance(artifact, dict) and "handoverFile" not in current:
        validate_instruction_detail_artifacts(current)
        return
    _rebind_report_access(current)
    restore_launch_files(path, current, _restored_message(current, launch_call))


def _restored_message(current: dict[str, Any], launch_call: dict[str, Any]) -> str:
    """The first message a receipt saved: the held seat's opening, or the launch call's prompt."""

    if current.get("heldSeat") is True:
        held_opening = current.get("heldOpeningPrompt")
        if not isinstance(held_opening, str):
            raise ValueError("The held seat has no stored opening handover; start it again.")
        return held_opening
    return _saved_first_message(launch_call)


def _same_request_receipt(path: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    current = _read_receipt(path)
    if (
        current is None
        or current.get("requestId") != receipt.get("requestId")
        or current.get("agentId") != receipt.get("agentId")
        or receipt_generation(current) != receipt_generation(receipt)
    ):
        raise HTTPException(status_code=409, detail="The prepared launch receipt was replaced.")
    return current


def _leaf_is_closing(receipt: dict[str, Any]) -> bool:
    selection = receipt.get("selection")
    archive = receipt.get("leafArchive")
    return (
        receipt.get("role") in LEAF_ROLES
        and isinstance(selection, dict)
        and selection.get("role") == receipt.get("role")
        and isinstance(selection.get("taskDocumentRef"), dict)
        and isinstance(archive, dict)
        and archive.get("closing") is True
        and archive.get("taskDocumentRef") == selection["taskDocumentRef"]
    )


def _refuse_closing_launch(
    config: McpRuntimeConfig,
    path: Path,
    receipt: dict[str, Any],
    *,
    creation_returned: bool = False,
    retried_agent_id: str | None = None,
) -> JSONResponse:
    # Archival already depends on receipts; resolve that owner only on the retired-start route.
    from agents_remember.cli.role_launch_archive import refuse_retired_start  # noqa: PLC0415

    refused = refuse_retired_start(
        config,
        path,
        receipt,
        creation_returned=creation_returned,
        retried_agent_id=retried_agent_id,
    )
    return JSONResponse(_public_execution(refused), status_code=409)


def _lost_agent_advice(receipt: dict[str, Any], lost_agent_id: str) -> str:
    """What becomes of an agent that can never be given its first message, by role class."""

    if canonical_role(str(receipt.get("role", ""))) in TASKLESS_ROLES:
        # A taskless role keeps one receipt per request, and no later start archives an agent.
        return (
            "Start the role again; a start of this role archives no agent, so archive agent "
            f"{lost_agent_id} in Paseo by hand."
        )
    return "Start the role again; that launch archives the agent."


def _bind_task_report_access(workspace: Path, task_reports: Path) -> Path:
    """Expose only this task's canonical reports from inside its enclosure group folder.

    Only existing alias bindings use this restoration path. New starts use real role-reports;
    existing enclosures keep their recorded access path until they close.
    """

    link = workspace / REPORT_ACCESS_LINK
    target = task_reports.resolve()
    if link.is_symlink():
        if link.resolve() != target:
            raise ValueError(
                "The enclosure task-report link points outside the selected task's report folder."
            )
        return link
    if link.exists():
        raise ValueError(
            "The enclosure task-report path is occupied by a non-link; refusing to replace it."
        )
    link.symlink_to(target, target_is_directory=True)
    return link


def _rebind_report_access(receipt: dict[str, Any]) -> None:
    """Put a leaf's report-access link back when it is gone, as its first launch created it.

    A leaf agent is given its report and its artifact through that link, and a retry does not
    pass through the preparation that binds it. Only a missing link is created, and only where
    the receipt agrees with itself: the link has the name and the folder a first launch gives
    it, the artifact's path runs through it, and the artifact's recorded place lies under the
    folder the link is to lead to. Whatever else is at the link's name, and a receipt that does
    not agree with itself, is left to the artifact check, which then refuses and says why.
    """

    workspace = receipt.get("workspace")
    artifact = receipt.get("handoverArtifact")
    if not isinstance(workspace, dict) or not isinstance(artifact, dict):
        return
    folder = workspace.get("path")
    access = workspace.get("taskReportAccessRoot")
    reports = workspace.get("taskReportRoot")
    if not isinstance(folder, str) or not isinstance(access, str) or not isinstance(reports, str):
        return
    link = Path(access)
    if (
        link != Path(folder) / REPORT_ACCESS_LINK
        or not _lies_under(artifact.get("path"), link)
        or not _lies_under(artifact.get("canonicalPath"), Path(reports))
    ):
        return
    if link.is_symlink() or link.exists() or not link.parent.is_dir() or not Path(reports).is_dir():
        return
    _bind_task_report_access(link.parent, Path(reports))


def _lies_under(path: Any, folder: Path) -> bool:
    """Whether a recorded path names a place below ``folder``, read as it is written."""

    if not isinstance(path, str) or ".." in Path(path).parts:
        return False
    return Path(path) != folder and Path(path).is_relative_to(folder)


def _saved_first_message(launch_call: dict[str, Any]) -> str:
    agent = launch_call.get("agent")
    message = agent.get("prompt") if isinstance(agent, dict) else None
    if not isinstance(message, str):
        raise ValueError("The saved launch call has no first message for its handover artifact.")
    return message


def _replaced_agent_id(receipt: dict[str, Any]) -> str | None:
    """The agent a new execution on the same selection archives before it creates its own.

    That is the closed execution's agent, or the agent that execution itself still had to archive
    when the runtime refused it.
    """

    reference = receipt.get("execution")
    if isinstance(reference, dict) and host_port().owns_execution(reference):
        agent_id = reference.get("agentId")
        if isinstance(agent_id, str) and agent_id:
            return agent_id
    pending = receipt.get("pendingArchiveAgentId")
    return pending if isinstance(pending, str) and pending else None


def _receipt_path(
    config: McpRuntimeConfig,
    selection: RoleSelection,
    request_id: uuid.UUID | None = None,
) -> Path:
    if selection.role == "investigator":
        if request_id is None:
            raise ValueError("An Investigator receipt requires its exact requestId.")
        return investigator_receipt_path(config, selection, request_id)
    if selection.role in TASKLESS_ROLES:
        if request_id is None:
            raise ValueError("A taskless role execution receipt requires its durable requestId.")
        return _taskless_session_directory(config, selection.role) / f"{request_id}.json"
    return _legacy_receipt_path(config, selection)


def _legacy_receipt_path(config: McpRuntimeConfig, selection: RoleSelection) -> Path:
    topology = TaskDocumentTopology(config.coordination_root)
    role = selection.role
    ref = (
        selection.task_document_ref
        if role in LEAF_ROLES
        else selection.master_document_ref
        if role == "manager"
        else selection.sprint_document_ref
        if role == "orchestrator"
        else None
    )
    key = digest(selection_binding(selection))[:24]
    if ref:
        parent = topology.path_for_ref(ref).parent
        return receipt_holder(parent) / f"{role}-{key}.json"
    return receipt_holder(config.coordination_root) / f"{role}-{key}.json"


def _taskless_session_directory(config: McpRuntimeConfig, role: str) -> Path:
    if canonical_role(role) not in TASKLESS_ROLES:
        raise ValueError(
            "Per-request role execution receipts are reserved for taskless project roles."
        )
    return taskless_session_directory(config.coordination_root, role)


def _message_binding_projection_reference(
    config: McpRuntimeConfig,
    request_id: uuid.UUID,
    binding: dict[str, Any],
) -> dict[str, str]:
    body = message_binding_projection_bytes(binding)
    path = message_binding_projection_path(config, request_id)
    return {
        "path": path.as_posix(),
        "sha256": hashlib.sha256(body).hexdigest(),
    }


def _place_message_binding_projection(
    config: McpRuntimeConfig,
    request_id: uuid.UUID,
    binding: dict[str, Any],
    expected_reference: dict[str, str],
) -> bool:
    """Create or reuse the binding file of one request id; say whether this call created it.

    Only the launch that created the file may take it back when it is refused afterwards.
    """
    reference = _message_binding_projection_reference(config, request_id, binding)
    if reference != expected_reference:
        raise ValueError("The message-binding projection reference does not match its content.")
    path = Path(reference["path"])
    body = message_binding_projection_bytes(binding)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if message_binding_projection_matches(path, body):
        return False

    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path, follow_symlinks=False)
        except FileExistsError:
            if not message_binding_projection_matches(path, body):
                raise ValueError(
                    "This request ID already has a different immutable message-binding projection."
                ) from None
            return False
    finally:
        Path(temporary).unlink(missing_ok=True)
    return True


def _verify_message_binding_projection(
    config: McpRuntimeConfig,
    request_id: uuid.UUID,
    binding: dict[str, Any],
    expected_reference: dict[str, str],
) -> None:
    reference = _message_binding_projection_reference(config, request_id, binding)
    if reference != expected_reference:
        raise ValueError("This request ID is already bound to different message content.")
    if not message_binding_projection_matches(
        Path(reference["path"]), message_binding_projection_bytes(binding)
    ):
        raise ValueError("The saved native message-binding projection is missing.")


def message_binding_projection_path(config: McpRuntimeConfig, request_id: uuid.UUID) -> Path:
    return (
        receipt_holder(config.coordination_root) / "message-bindings" / f"{request_id}.json"
    ).resolve(strict=False)


def _migrate_taskless_legacy_receipt(config: McpRuntimeConfig, selection: RoleSelection) -> None:
    """Move old taskless receipts while Start or Revive owns the dispatch lock."""
    _move_taskless_legacy_receipts(_plan_taskless_legacy_receipt_moves(config, selection))


def _plan_taskless_legacy_receipt_moves(
    config: McpRuntimeConfig, selection: RoleSelection
) -> list[_TasklessLegacyReceiptMove]:
    """Discover legacy receipt sources without writing or checking their destinations."""
    if selection.role != "architect":
        return []
    legacy = _legacy_receipt_path(config, selection)
    expected_selection = selection_binding(selection)
    moves = []
    for source in _legacy_taskless_receipt_sources(legacy):
        receipt = _read_receipt(source)
        if receipt is None:
            continue
        if receipt.get("role") != selection.role or receipt.get("selection") != expected_selection:
            if source == legacy:
                raise HTTPException(
                    status_code=409,
                    detail="A legacy taskless receipt does not match this role selection.",
                )
            continue
        request_id = _legacy_taskless_receipt_request_id(receipt)
        moves.append(
            _TasklessLegacyReceiptMove(
                source, _receipt_path(config, selection, request_id), receipt
            )
        )
    return moves


def _legacy_taskless_receipt_sources(legacy: Path) -> list[Path]:
    sources = [legacy]
    history = legacy.parent / "history"
    try:
        history_mode = history.lstat().st_mode
    except FileNotFoundError:
        return sources
    except OSError as error:
        raise HTTPException(
            status_code=409,
            detail="The legacy taskless execution history cannot be inspected safely.",
        ) from error
    if not stat.S_ISDIR(history_mode):
        raise HTTPException(
            status_code=409, detail="The legacy taskless execution history is not a safe directory."
        )
    sources.extend(sorted(history.glob("*.json")))
    return sources


def _legacy_taskless_receipt_request_id(receipt: dict[str, Any]) -> uuid.UUID:
    try:
        return uuid.UUID(str(receipt.get("requestId")))
    except (ValueError, TypeError, AttributeError) as error:
        raise HTTPException(
            status_code=409, detail="A legacy taskless receipt has no valid requestId."
        ) from error


def _require_taskless_migration_target_available(target: Path) -> None:
    try:
        target.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        raise HTTPException(
            status_code=409,
            detail="A request-addressed taskless receipt cannot be inspected safely.",
        ) from error
    raise HTTPException(
        status_code=409,
        detail="A request-addressed taskless receipt already exists; legacy migration refused to overwrite it.",
    )


def _move_taskless_legacy_receipts(moves: list[_TasklessLegacyReceiptMove]) -> None:
    """Validate all current destinations before linking or removing any source."""
    targets: set[Path] = set()
    for move in moves:
        if move.target in targets:
            raise HTTPException(
                status_code=409,
                detail="Legacy taskless receipts collide on requestId; no records were moved.",
            )
        targets.add(move.target)
        _require_taskless_migration_target_available(move.target)
    for move in moves:
        with exclusive_file_lock(move.source, "role execution receipt"):
            _same_request_receipt(move.source, move.receipt)
            _place_migrated_receipt(move)


def _place_migrated_receipt(move: _TasklessLegacyReceiptMove) -> None:
    move.target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(move.source, move.target, follow_symlinks=False)
        move.source.unlink()
    except FileExistsError as error:
        raise HTTPException(
            status_code=409,
            detail="A request-addressed taskless receipt appeared during migration; no receipt was overwritten.",
        ) from error
    except OSError as error:
        raise HTTPException(
            status_code=409,
            detail="Legacy taskless receipts could not be moved without risking an overwrite.",
        ) from error


def _taskless_execution_receipts(
    config: McpRuntimeConfig, selection: RoleSelection
) -> list[tuple[Path, dict[str, Any]]]:
    return (
        investigator_receipts(config, selection)
        if selection.role == "investigator"
        else taskless_execution_receipts(config, selection)
    )


def _receipt_address_matches(
    receipt: dict[str, Any], selection: RoleDispatchRequest | RoleResultRequest
) -> bool:
    request_id = selection.request_id
    if selection.role in TASKLESS_ROLES:
        request_matches = request_id is not None and receipt.get("requestId") == str(request_id)
    elif isinstance(selection, RoleDispatchRequest) and selection.action == "revive":
        request_matches = True
    else:
        request_matches = request_id is None or receipt.get("requestId") == str(request_id)
    return matches_selection(receipt, selection) and request_matches


def _public_execution_flags(receipt: dict[str, Any], status: Any) -> dict[str, bool]:
    from agents_remember.cli.pipeline.seat_store import (  # noqa: PLC0415
        is_guided_pipeline_receipt,
    )

    pipeline_seat = is_guided_pipeline_receipt(receipt)
    if pipeline_seat:
        can_start = status == "rejected" or isinstance(receipt.get("retiredBy"), dict)
    elif canonical_role(str(receipt.get("role", ""))) in TASKLESS_ROLES:
        # Taskless roles admit a fresh deliberate session under a new requestId; unresolved requests remain guarded.
        can_start = status in {
            "running",
            "stopped",
            "completed",
            "failed",
            "rejected",
            "interrupted",
        }
    else:
        can_start = status in {"completed", "failed", "stopped", "rejected"}
    can_revive = False if pipeline_seat else receipt.get("canRevive") is True
    can_retry = (
        False
        if pipeline_seat
        else (
            status in {"starting", "unknown"}
            or (status == "rejected" and bool(receipt.get("stepUp")))
        )
        and isinstance(receipt.get("replayRequest"), dict)
    )
    return {"canStart": can_start, "canRevive": can_revive, "canRetry": can_retry}


def _public_execution(receipt: dict[str, Any]) -> dict[str, Any]:
    status = receipt.get("status")
    public = {
        **{
            key: receipt[key]
            for key in (
                "requestId",
                "role",
                "status",
                "createdAt",
                "updatedAt",
                "terminalObservedAt",
                "revivedAt",
                "detail",
                "warning",
                "secondCopyLoaded",
                "result",
                "capsuleOperation",
                "arMcpContext",
                "sessionOptions",
                "stepUp",
                "preparation",
                "choices",
                "instructionComposition",
                "taskDocumentFiles",
                "assignmentReadGrant",
                "predecessorCollectionError",
                "reportCollection",
                "bindingConfirmation",
                "canRevive",
                "executionKind",
                "pipelineProfile",
                "stopReason",
                "intakeMode",
                "repairRound",
                "pendingDelivery",
                "pipelineOutcome",
                "passAcknowledged",
            )
            if key in receipt
        },
        **_public_execution_flags(receipt, status),
    }
    if canonical_role(str(receipt.get("role", ""))) in LEAF_ROLES:
        _apply_leaf_holder(public, receipt, status)
    report = receipt.get("report")
    if isinstance(report, dict):
        path = report.get("path")
        canonical_path = report.get("canonicalPath")
        if isinstance(path, str) and isinstance(canonical_path, str):
            public["report"] = {
                "path": path,
                "canonicalPath": canonical_path,
                "available": Path(canonical_path).is_file(),
            }
    public["role"] = canonical_role(str(receipt.get("role", "")))
    if public["canRetry"]:
        selection = receipt.get("selection")
        if isinstance(selection, dict):
            retry_payload = {key: value for key, value in selection.items() if value is not None}
            override = receipt.get("requestedAgentOverride")
            if isinstance(override, dict):
                retry_payload["agentOverride"] = override
            public["retryPayload"] = retry_payload
            retry_payload.update(
                {"stepUp": receipt["requestedStepUp"]} if receipt.get("requestedStepUp") else {}
            )
    if _leaf_is_closing(receipt) and receipt["leafArchive"].get("startRefused") is True:
        _apply_leaf_closing(public, receipt)
    reference = receipt.get("execution")
    if isinstance(reference, dict):
        public["execution"] = {
            key: reference[key]
            for key in ("kind", "serverId", "workspaceId", "agentId")
            if isinstance(reference.get(key), str)
        }
    return _public_instruction_fields(public)


def _apply_leaf_holder(public: dict[str, Any], receipt: dict[str, Any], status: Any) -> None:
    """Name the leaf seat's holder while it holds the seat."""
    _apply_leaf_holder_fields(public, receipt, status, _replaced_agent_id(receipt))


def _write_receipt(
    path: Path,
    receipt: dict[str, Any],
    *,
    archive_update: bool = False,
    prior_generation: int | None = None,
) -> None:
    with exclusive_file_lock(path, "role execution receipt"):
        current = _read_receipt(path)
        if current is None:
            raise HeldSeatClosed(str(receipt.get("agentId")), "receipt-moved")
        preserve_held_closure(current, receipt, prior_generation)
        if current.get("requestId") == receipt.get("requestId"):
            if current.get("leafCreateEntered") is True and prior_generation is None:
                receipt["leafCreateEntered"] = True
            if not archive_update and _leaf_is_closing(current):
                _preserve_leaf_archive(current, receipt)
            if prior_generation is None:
                preserve_retirement(current, receipt)
        role_receipt_files._replace_receipt_bytes(path, receipt)


def _preserve_leaf_archive(current: dict[str, Any], receipt: dict[str, Any]) -> None:
    receipt["leafArchive"] = current["leafArchive"]
    if "pendingArchiveAgentId" in current:
        receipt["pendingArchiveAgentId"] = current["pendingArchiveAgentId"]
    else:
        receipt.pop("pendingArchiveAgentId", None)
    if current["leafArchive"].get("startRefused") is True:
        for key in ("status", "detail", "replayRequest"):
            if key in current:
                receipt[key] = current[key]
            else:
                receipt.pop(key, None)
        receipt["canRevive"] = False


def _archived_receipt_for_selection(
    path: Path, selection: RoleDispatchRequest
) -> dict[str, Any] | None:
    """The agent to archive when a task-bound selection has no receipt but an archived one.

    The newest receipt in the history that belongs to this selection names it, as
    :func:`_replaced_agent_id` reads it. Archiving an agent a second time is harmless. Taskless
    roles keep one receipt per request and archive none.
    """

    if selection.role in TASKLESS_ROLES:
        return None
    expected = selection_binding(selection)
    archived: list[dict[str, Any]] = []
    for candidate in (path.parent / "history").glob("*.json"):
        try:
            receipt = _read_receipt(candidate)
        except HTTPException:
            continue  # an unreadable archived receipt names no agent and blocks no launch
        if receipt and receipt.get("selection") == expected:
            archived.append(receipt)
    if not archived:
        return None
    previous = max(archived, key=lambda row: str(row.get("createdAt", "")))
    reserved = replacement_request_of(previous)
    if reserved is not None and reserved != str(selection.request_id):
        raise HTTPException(
            status_code=409,
            detail=f"This predecessor has an unfinished replacement. Retry start request {reserved}.",
        )
    return previous


def _refuse_reused_request_id(
    config: McpRuntimeConfig, path: Path, request: RoleDispatchRequest
) -> None:
    """Refuse a request id that already belongs elsewhere, before anything is prepared for it.

    Called for a request whose id no receipt at its address carries. Its id may be the id of an
    archived execution of the task folder, which can neither be launched again nor archived a
    second time, or of a request on another selection, whose message-binding file is written
    once. A message-binding file under the id that does not record this selection, whatever it
    holds instead, refuses the request as well: the write-once rule would refuse it later, after
    the enclosure and the handover were prepared.
    """

    archived = path.parent / "history" / f"{request.request_id}.json"
    if archived.exists() or archived.is_symlink():
        raise HTTPException(
            status_code=409,
            detail=(
                f"Request id {request.request_id} belongs to an archived execution of this "
                "AR role selection's task folder; start again under a new request id."
            ),
        )
    binding_file = message_binding_projection_path(config, request.request_id)
    if not binding_file.exists():
        return
    try:
        bound = json.loads(binding_file.read_text("utf-8"))
    except (OSError, ValueError):
        bound = None
    selection = bound.get("selection") if isinstance(bound, dict) else None
    if selection == selection_binding(request):
        return
    if isinstance(selection, dict):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Request id {request.request_id} is already bound to another AR role selection "
                f"({selection.get('role')}); nothing was prepared for this request."
            ),
        )
    raise HTTPException(
        status_code=409,
        detail=(
            f"Request id {request.request_id} already has a message-binding file that does not "
            f"record this AR role selection ({binding_file}); nothing was prepared for this "
            "request. Start again under a new request id."
        ),
    )


def _discard_message_binding_projection(config: McpRuntimeConfig, request_id: uuid.UUID) -> None:
    """Remove the binding file of a request that was refused after the file was written."""

    message_binding_projection_path(config, request_id).unlink(missing_ok=True)
