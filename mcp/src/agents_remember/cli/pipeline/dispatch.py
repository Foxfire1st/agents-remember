"""Native direct and held start orchestration for guided-pipeline Curator seats.

Validates profile and workspace preconditions, reconciles or settles replaced predecessors via
``PipelineSeatStore``, attaches the foreground Paseo observer, and spawns the initial detached
worker through ``process_control.spawn_pipeline_worker``.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from agents_remember.application.curation_pipeline.backends import preflight
from agents_remember.application.role_launch_context import RoleLaunchContext, selection_binding
from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.pipeline.intake import determine_direct_start_intake
from agents_remember.cli.pipeline.observer_journal import ObserverAttachError
from agents_remember.cli.pipeline.observer_session import (
    commit_observer_attachment_to_receipt,
    ensure_pipeline_observer,
)
from agents_remember.cli.pipeline.options import (
    EffectiveCuratorDecision,
    load_curator_settings,
    profile_validation_error,
    resolve_effective_curator_decision,
)
from agents_remember.cli.pipeline.process_control import (
    PipelineSpawnOptions,
    pipeline_canonical_report_path,
    pipeline_runner_stderr_path,
    pipeline_scratch_dir,
    spawn_pipeline_worker,
)
from agents_remember.cli.pipeline.seat_store import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    PipelineSeatStore,
    is_guided_pipeline_receipt,
    now_iso,
    pipeline_profile_observed_effort,
)
from agents_remember.cli.role_activity import publish_receipt_role_agent
from agents_remember.cli.role_launch_workspace import _resolve_workspace
from agents_remember.cli.role_receipt_files import RECEIPT_SCHEMA
from agents_remember.cli.role_retirement_receipt import Retirement, settle_retirement
from agents_remember.cli.seat_variant_rows import seat_launch_knobs
from agents_remember.errors import CurationBackendError, HostCallFailure
from agents_remember.kernel._agentic_settings_core import CURATOR_PIPELINE_HARNESS
from agents_remember.kernel.agentic_settings import AgenticSettings, CuratorProfileSettings
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import host_port
from agents_remember.models.role_launcher import RoleDispatchRequest
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract


@dataclass(frozen=True, slots=True)
class PipelineStartContext:
    """Bundled start arguments for guided-pipeline Curator dispatch."""

    started_by: StartingAgent | None
    held: bool
    path: Path
    request_digest: str


def _validate_pipeline_profile_for_start(
    config: McpRuntimeConfig,
    settings: AgenticSettings,
    context: RoleLaunchContext,
    request: RoleDispatchRequest,
) -> tuple[str, CuratorProfileSettings]:
    knobs = seat_launch_knobs(settings, context)
    explicit = request.agent_override.model_id if request.agent_override is not None else None
    configured = knobs.model if knobs.harness == CURATOR_PIPELINE_HARNESS else None
    try:
        profile_name = preflight.resolve_profile_name(
            settings.curator_pipeline,
            explicit if explicit is not None else configured,
            infer_sole=False,
        )
    except CurationBackendError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    profile = settings.curator_pipeline.profiles[profile_name]
    if err := profile_validation_error(config, profile_name, profile):
        raise HTTPException(status_code=409, detail=err)
    return profile_name, profile


def _build_initial_pipeline_receipt(
    config: McpRuntimeConfig,
    context: RoleLaunchContext,
    request: RoleDispatchRequest,
    start_ctx: PipelineStartContext,
    profile_info: tuple[str, CuratorProfileSettings, WorktreeContract],
) -> dict[str, Any]:
    from agents_remember.cli.paseo_launch import (  # noqa: PLC0415
        agent_labels,
        agent_title,
        workspace_call,
        workspace_placement,
    )

    profile_name, profile, contract = profile_info
    assert context.effective_task is not None
    assert contract.memory_worktree is not None
    report_path = pipeline_canonical_report_path(context, request.request_id)
    scratch_root = pipeline_scratch_dir(contract.worktree_group, request.request_id, 1).parent
    now, contract_path = now_iso(), contract.contract_path.resolve()
    effort = pipeline_profile_observed_effort(profile)
    folder = contract.worktree_group.resolve().as_posix()
    launch_spec: dict[str, Any] = {
        "profileName": profile_name,
        "profileKind": profile.kind,
        "profileTarget": (
            profile.base_url if profile.kind == "openai_compatible" else profile.harness
        ),
        "profileModel": profile.model,
        **({"profileEffort": effort} if effort is not None else {}),
        "configPath": config.config_path.resolve().as_posix(),
        "contractPath": contract_path.as_posix(),
        "worktreeGroup": folder,
        "coordinationRoot": config.coordination_root.resolve().as_posix(),
        "repoId": contract.repo_name,
        "leafId": context.effective_task.document.id,
        "reportPath": report_path.as_posix(),
        "scratchRoot": scratch_root.as_posix(),
        "observerWorkspace": workspace_call(workspace_placement(context, folder)),
        "observerTitle": agent_title(context),
        "observerLabels": agent_labels(context, request.request_id),
    }
    return {
        "schema": RECEIPT_SCHEMA,
        "requestId": str(request.request_id),
        "role": "curator",
        "selection": selection_binding(request),
        "requestDigest": start_ctx.request_digest,
        "agentId": str(uuid.uuid4()),
        "parentAgentId": (
            start_ctx.started_by.agent_id if start_ctx.started_by is not None else None
        ),
        "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
        "pipelineProfile": profile_name,
        "pipelineLaunchSpec": launch_spec,
        "repairRound": 1,
        "runnerStderrLog": pipeline_runner_stderr_path(
            contract.worktree_group, request.request_id
        ).as_posix(),
        "innerSeatIds": [],
        "uncertainInnerSeatIds": [],
        "hostAgentExists": False,
        "heldStoreGeneration": 0,
        "workspace": {
            "path": folder,
            "contractPath": contract_path.as_posix(),
            "lifecycleId": contract.lifecycle_id,
            "codeRoot": contract.code_worktree.resolve().as_posix(),
            "memoryRoot": contract.memory_worktree.resolve().as_posix(),
            "scratchRoot": scratch_root.as_posix(),
        },
        "report": {"path": report_path.as_posix(), "canonicalPath": report_path.as_posix()},
        "choices": {
            "agent": {"value": CURATOR_PIPELINE_HARNESS, "source": "our settings"},
            "model": {"value": profile_name, "source": "our settings"},
        },
        "createdAt": now,
        "updatedAt": now,
    }


def _settle_replaced_paseo_predecessor(
    config: McpRuntimeConfig,
    receipt_path: Path,
    prior_receipt: Mapping[str, Any],
    successor_id: str,
) -> None:
    """Archive a replaced live non-pipeline Paseo Curator and settle its history receipt."""
    from agents_remember.cli.role_held_store import (  # noqa: PLC0415
        held_seat_ref,
        settle_held_store,
    )

    if (
        is_guided_pipeline_receipt(prior_receipt)
        or prior_receipt.get("hostAgentExists") is False
        or isinstance(prior_receipt.get("retiredBy"), dict)
    ):
        return
    pred_id = str(prior_receipt.get("agentId") or "")
    prev_req = str(prior_receipt.get("requestId") or "")
    if not pred_id or not prev_req:
        return
    history_path = receipt_path.parent / "history" / f"{prev_req}.json"
    try:
        reply = host_port().archive_seat(config, pred_id)
    except HostCallFailure as error:
        PipelineSeatStore.restore_predecessor(receipt_path, history_path, prior_receipt)
        raise HTTPException(
            status_code=502,
            detail=(
                f"Could not archive replaced Paseo Curator {pred_id} before starting pipeline: "
                f"{error}"
            ),
        ) from error
    if not (getattr(reply, "archived", False) is True or getattr(reply, "found", True) is False):
        PipelineSeatStore.restore_predecessor(receipt_path, history_path, prior_receipt)
        raise HTTPException(
            status_code=409,
            detail=(
                f"Replaced Paseo Curator {pred_id} could not be confirmed archived; "
                "refusing to start a second Curator on this leaf."
            ),
        )
    hist = PipelineSeatStore.read_locked(history_path) if history_path.is_file() else None
    pending = hist.get("retireIntent") if isinstance(hist, dict) else None
    if isinstance(hist, dict) and isinstance(pending, dict):
        caller_id, repl = pending.get("callerAgentId"), pending.get("replacementRequestId")
        intent = Retirement(
            str(pending.get("caller") or "the launcher"),
            caller_id if isinstance(caller_id, str) else None,
            str(pending.get("reason") or "replaced by guided-pipeline Curator"),
            str(pending.get("detail") or f"Replaced by {successor_id}"),
            repl if isinstance(repl, str) else successor_id,
        )
        settle_retirement(history_path, hist, intent, host_state="archived")
        return
    with contextlib.suppress(Exception):
        settle_held_store(
            held_seat_ref(history_path, hist or dict(prior_receipt)), host_state="archived"
        )


def _reconcile_pipeline_predecessor(
    config: McpRuntimeConfig,
    request: RoleDispatchRequest,
    start_ctx: PipelineStartContext,
    existing: dict[str, Any] | None,
) -> JSONResponse | None:
    if existing is None:
        return None
    from agents_remember.cli.role_launch_liveness import (  # noqa: PLC0415
        _reconcile_prior_execution,
        _Replacement,
    )

    prior = _reconcile_prior_execution(
        config,
        start_ctx.path,
        request,
        start_ctx.request_digest,
        _Replacement(
            start_ctx.started_by,
            request.replaces_agent_id,
            request.replaces_interrupt_turn,
            str(request.request_id),
        ),
    )
    if prior is not None:
        return prior
    if (
        request.replaces_agent_id is not None
        and existing.get("agentId") == request.replaces_agent_id
    ):
        _settle_replaced_paseo_predecessor(
            config, start_ctx.path, existing, str(request.request_id)
        )
    return None


def _prepare_pipeline_start_inputs(
    config: McpRuntimeConfig, context: RoleLaunchContext, start_ctx: PipelineStartContext
) -> tuple[WorktreeContract, str | None, dict[str, Any] | None]:
    contract = load_contract(Path(_resolve_workspace(config, context)["contractPath"]).resolve())
    if contract.memory_worktree is None or not contract.memory_worktree.is_dir():
        raise HTTPException(
            status_code=409,
            detail="The leaf enclosure has no memory worktree for guided curation.",
        )
    if start_ctx.held:
        return contract, None, None
    mode, evidence = determine_direct_start_intake(
        config, context, contract, started_by=start_ctx.started_by
    )
    return contract, mode, evidence


def _launch_initial_pipeline_receipt(
    config: McpRuntimeConfig,
    receipt_path: Path,
    receipt: dict[str, Any],
    intake: tuple[str | None, dict[str, Any] | None],
) -> dict[str, Any]:
    from agents_remember.cli.pipeline.delivery_intents import (  # noqa: PLC0415
        commit_and_notify_spawn_failure,
    )

    profile_name, (intake_mode, intake_evidence) = str(receipt["pipelineProfile"]), intake
    if intake_mode is None:
        receipt.update(
            status="held",
            heldSeat=True,
            execution={},
            detail=(
                f"Guided-pipeline Curator reserved (held, profile={profile_name}); "
                "waiting for checked Reviewer code PASS intake."
            ),
        )
    else:
        receipt.update(
            status="starting",
            startingAt=receipt.get("updatedAt") or now_iso(),
            heldSeat=False,
            intakeMode=intake_mode,
            intakeEvidence=intake_evidence,
            execution={"kind": GUIDED_PIPELINE_EXECUTION_KIND, "agentId": receipt["agentId"]},
            detail=f"Starting guided curation pipeline ({profile_name}, {intake_mode}).",
        )
    if not PipelineSeatStore.create_new(receipt_path, receipt):
        raise HTTPException(
            status_code=409,
            detail="Another launch of this AR role selection started at the same moment.",
        )
    publish_receipt_role_agent(config, receipt)
    if intake_mode is None:
        return receipt
    try:
        observer = ensure_pipeline_observer(config, receipt_path, receipt, intake_mode=intake_mode)
        attached = commit_observer_attachment_to_receipt(config, receipt_path, receipt, observer)
    except ObserverAttachError as error:
        commit_and_notify_spawn_failure(config, receipt_path, receipt, detail=str(error))
        raise HTTPException(status_code=502, detail=str(error)) from error
    spawn = spawn_pipeline_worker(
        config,
        receipt_path,
        attached,
        PipelineSpawnOptions(
            mode="initial",
            detail=f"Guided curation pipeline running ({profile_name}, {intake_mode}).",
        ),
    )
    if not spawn.ok:
        raise HTTPException(
            status_code=500, detail=f"Failed to start guided curation pipeline: {spawn.error}"
        )
    return spawn.receipt or PipelineSeatStore.read_locked(receipt_path) or attached


def start_pipeline_curator_execution(
    config: McpRuntimeConfig,
    context: RoleLaunchContext,
    request: RoleDispatchRequest,
    start_ctx: PipelineStartContext,
    *,
    decision: EffectiveCuratorDecision | None = None,
) -> JSONResponse | None:
    """Start or reserve a guided-pipeline Curator seat if resolved harness is ``curator-pipeline``."""
    from agents_remember.cli.role_launch_receipts import _public_execution  # noqa: PLC0415

    if context.role != "curator":
        return None
    effective = decision or resolve_effective_curator_decision(
        config, context, step_up=request.step_up, agent_override=request.agent_override
    )
    if not effective.targets_pipeline:
        return None
    if context.effective_task is None:
        raise HTTPException(
            status_code=409,
            detail="Guided curation pipeline Curator requires a leaf task selection.",
        )
    profile_name, profile = _validate_pipeline_profile_for_start(
        config, load_curator_settings(config, context), context, request
    )
    existing = PipelineSeatStore.read_locked(start_ctx.path)
    if (
        existing is not None
        and existing.get("requestId") == str(request.request_id)
        and (replayed := _reconcile_pipeline_predecessor(config, request, start_ctx, existing))
        is not None
    ):
        return replayed
    contract, intake_mode, intake_evidence = _prepare_pipeline_start_inputs(
        config, context, start_ctx
    )
    if (
        reconciled := _reconcile_pipeline_predecessor(config, request, start_ctx, existing)
    ) is not None:
        return reconciled
    receipt = _build_initial_pipeline_receipt(
        config, context, request, start_ctx, (profile_name, profile, contract)
    )
    step_warning = effective.selected_defaults.get("stepUpWarning")
    if isinstance(step_warning, str) and step_warning.strip():
        receipt["warning"] = step_warning.strip()
    final = _launch_initial_pipeline_receipt(
        config, start_ctx.path, receipt, (intake_mode, intake_evidence)
    )
    return JSONResponse(_public_execution(final))


__all__ = [
    "PipelineStartContext",
    "start_pipeline_curator_execution",
]
