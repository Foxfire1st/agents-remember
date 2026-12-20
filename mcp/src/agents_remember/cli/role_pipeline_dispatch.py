"""Native dispatch, catalog options, and leaf-occupancy helpers for guided-pipeline Curator seats.

Keeps ``role_launch_routes``, ``role_start_execution``, ``paseo_catalog``, and
``role_launch_liveness`` lean while enforcing user-layer authority, override
isolation, checked Reviewer intake, and terminal occupancy.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from agents_remember.application.curation_pipeline.backends.preflight import (
    host_seat_exclusion_error,
    resolve_profile_name,
)
from agents_remember.application.curation_pipeline.backends.token_gate import compute_prompt_budget
from agents_remember.application.role_launch_context import RoleLaunchContext, selection_binding
from agents_remember.cli.role_activity import (
    publish_receipt_role_agent,
    unpublish_receipt_role_agent,
)
from agents_remember.cli.role_launch_workspace import _resolve_workspace
from agents_remember.cli.role_pipeline_intake import determine_direct_start_intake
from agents_remember.cli.role_pipeline_seat import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    apply_observed_pipeline_choices,
    build_curator_pipeline_agent_option,
    pipeline_canonical_report_path,
    pipeline_process_liveness,
    pipeline_profile_observed_effort,
    pipeline_runner_stderr_path,
    pipeline_scratch_dir,
    reconcile_running_pipeline_receipt,
    settle_pipeline_inner_seats,
    spawn_pipeline_execution,
    stop_pipeline_process,
)
from agents_remember.cli.role_retirement_receipt import (
    Retirement,
    hold_retirement,
    settle_retirement,
)
from agents_remember.cli.seat_variant_rows import seat_launch_knobs
from agents_remember.errors import CurationBackendError
from agents_remember.kernel._agentic_settings_core import CURATOR_PIPELINE_HARNESS
from agents_remember.kernel.agentic_settings import (
    AgenticSettings,
    load_agentic_settings,
    user_agentic_settings_path,
)
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.role_launcher import RoleDispatchRequest
from agents_remember.worktrees.worktree_contract import load_contract


def _load_curator_settings(config: McpRuntimeConfig, context: RoleLaunchContext) -> AgenticSettings:
    repository = context.effective_task.ref.repository if context.effective_task else None
    scope = config.repositories.get(repository) if repository else None
    return load_agentic_settings(config.coordination_root, repo_root=scope.path if scope else None)


def resolve_pipeline_choice(
    config: McpRuntimeConfig,
    defaults: Mapping[str, Any],
    call: Mapping[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    """Resolve ``curator-pipeline`` selection with strict override isolation, or return ``None``."""
    call_agent = call.get("agentId")
    settings_agent = defaults.get("agent")
    effective_agent = call_agent if call_agent is not None else settings_agent
    if effective_agent != CURATOR_PIPELINE_HARNESS:
        return None
    if defaults.get("role") != "curator":
        raise ValueError(
            f"{CURATOR_PIPELINE_HARNESS!r} is admitted only for role 'curator', not "
            f"{defaults.get('role')!r}."
        )
    settings = load_agentic_settings(config.coordination_root)
    explicit_model = call.get("modelId")
    configured_model = defaults.get("model") if settings_agent == CURATOR_PIPELINE_HARNESS else None
    try:
        profile_name = resolve_profile_name(
            settings.curator_pipeline,
            explicit_model if explicit_model is not None else configured_model,
            infer_sole=False,
        )
    except CurationBackendError as error:
        raise ValueError(str(error)) from error
    profile = settings.curator_pipeline.profiles[profile_name]
    if profile.kind == "host_seat":
        err = host_seat_exclusion_error(profile_name, profile, config)
        if err is not None:
            raise ValueError(err)
    if profile.max_context is None:
        raise ValueError(f"Profile {profile_name!r} is missing maxContext.")
    overhead = profile.harness_overhead_tokens if profile.kind == "host_seat" else 0
    compute_prompt_budget(
        profile.max_context, profile.effective_max_tokens, overhead_tokens=overhead
    )
    agent_source = "start call" if call_agent == CURATOR_PIPELINE_HARNESS else "our settings"
    model_source = (
        "start call"
        if explicit_model is not None
        else "our settings"
        if configured_model is not None
        else "curatorPipeline.defaultProfile"
    )
    choices: dict[str, Any] = {
        "agent": {"value": CURATOR_PIPELINE_HARNESS, "source": agent_source},
        "model": {"value": profile_name, "source": model_source},
        "effort": {"value": None, "source": "not applicable"},
        "serviceTier": {"value": None, "source": "not applicable"},
        "mode": {"value": None, "source": "not applicable"},
        "featureValues": {},
        "notes": {"value": None, "source": "not applicable"},
    }
    return CURATOR_PIPELINE_HARNESS, {
        "model": profile_name,
        "effort": None,
        "serviceTier": None,
        "mode": None,
        "featureValues": {},
        "extraArgs": None,
        "choices": choices,
    }


@dataclass(frozen=True, slots=True)
class EffectiveCuratorDecision:
    """Single effective Curator launch classification shared across dispatch and options seams."""

    selected_defaults: dict[str, Any]
    effective_agent: str | None
    targets_pipeline: bool


def resolve_effective_curator_decision(
    config: McpRuntimeConfig,
    context: RoleLaunchContext,
    *,
    step_up: str | None = None,
    agent_override: Any = None,
) -> EffectiveCuratorDecision:
    """Compute one host-free effective Curator decision honoring step-up and override precedence."""
    from agents_remember.cli.role_launch_defaults import host_free_role_defaults  # noqa: PLC0415
    from agents_remember.cli.role_step_up_runtime import selected_defaults  # noqa: PLC0415

    base_defaults, _ = host_free_role_defaults(config, context)
    selected = selected_defaults(config, context, base_defaults, step_up)
    override_agent = agent_override.agent_id if agent_override is not None else None
    effective_agent = override_agent if override_agent is not None else selected.get("agent")
    return EffectiveCuratorDecision(
        selected_defaults=selected,
        effective_agent=effective_agent,
        targets_pipeline=(
            context.role == "curator" and effective_agent == CURATOR_PIPELINE_HARNESS
        ),
    )


def _paseo_down_options_fallback(
    settings: AgenticSettings,
    knobs: Any,
    pipeline_agent: dict[str, Any] | None,
    user_settings_file: str,
    paseo_error: str | None,
) -> dict[str, Any] | None:
    if pipeline_agent is None:
        return None
    has_local = any(
        profile.kind == "openai_compatible"
        for profile in settings.curator_pipeline.profiles.values()
    )
    if not has_local:
        return None
    if isinstance(knobs, EffectiveCuratorDecision):
        targets_pipeline = knobs.targets_pipeline
        configured_harness = knobs.effective_agent
        configured_model = knobs.selected_defaults.get("model")
    else:
        targets_pipeline = knobs.harness == CURATOR_PIPELINE_HARNESS
        configured_harness = knobs.harness
        configured_model = knobs.model
    if targets_pipeline:
        default_profile = configured_model or settings.curator_pipeline.default_profile
        available = bool(
            default_profile
            and default_profile in settings.curator_pipeline.profiles
            and settings.curator_pipeline.profiles[default_profile].kind == "openai_compatible"
        )
        default_agent: str | None = CURATOR_PIPELINE_HARNESS
        default_model: str | None = default_profile
        refusal_msg = (
            None
            if available
            else (
                f"Paseo runtime is unreachable ({paseo_error}); select a local "
                "openai_compatible profile instead of substituting automatically."
            )
        )
    else:
        default_agent = configured_harness
        default_model = configured_model
        available = False
        refusal_msg = (
            f"Paseo runtime is unreachable ({paseo_error}); your configured interactive Curator "
            f"({default_agent or 'default'}) is unavailable. Explicitly select 'Guided pipeline' "
            "with a local openai_compatible profile to run without Paseo."
        )
    refusal = {"refusal": refusal_msg} if refusal_msg is not None else {}
    return {
        "roleDefaults": {
            "agent": default_agent,
            "model": default_model,
            "effort": None,
            "serviceTier": None,
            "mode": None,
            "featureValues": {},
            "choices": {
                "agent": {"value": default_agent, "source": "our settings"},
                "model": {"value": default_model, "source": "our settings"},
            },
            "available": available,
            "settingsPath": user_settings_file,
            **refusal,
        },
        "agents": [pipeline_agent],
        "catalogOrigin": "curator-pipeline-local",
        "catalogDiscovery": {
            "source": "fresh",
            "readAt": None,
            "warning": (
                f"Paseo runtime is unreachable ({paseo_error}). Local openai_compatible "
                "Guided pipeline profiles remain available; host_seat profiles are unavailable."
            ),
        },
    }


def _curator_profile_refusal(
    config: McpRuntimeConfig,
    settings: AgenticSettings,
    profile_name: str | None,
    user_settings_file: str,
) -> str | None:
    profile = settings.curator_pipeline.profiles.get(profile_name) if profile_name else None
    if profile is None:
        return (
            f"Configured curator-pipeline profile {profile_name!r} is not defined in "
            f"{user_settings_file}."
        )
    if profile.kind == "host_seat":
        exclusion_err = host_seat_exclusion_error(profile_name or "", profile, config)
        if exclusion_err is not None:
            return exclusion_err
    if profile.max_context is None:
        return f"Configured curator-pipeline profile {profile_name!r} is missing maxContext."
    overhead = profile.harness_overhead_tokens if profile.kind == "host_seat" else 0
    try:
        compute_prompt_budget(
            profile.max_context, profile.effective_max_tokens, overhead_tokens=overhead
        )
    except ValueError as error:
        return str(error)
    return None


def _apply_curator_defaults_override(
    config: McpRuntimeConfig,
    settings: AgenticSettings,
    knobs: Any,
    role_defaults: dict[str, Any],
    user_settings_file: str,
) -> None:
    role_defaults["settingsPath"] = user_settings_file
    if isinstance(knobs, EffectiveCuratorDecision):
        if not knobs.targets_pipeline:
            return
        configured_model = knobs.selected_defaults.get("model")
    else:
        if knobs.harness != CURATOR_PIPELINE_HARNESS:
            return
        configured_model = knobs.model
    profile_name = configured_model or settings.curator_pipeline.default_profile
    prior_refusal = (
        str(role_defaults["refusal"])
        if role_defaults.get("available") is False and role_defaults.get("refusal")
        else None
    )
    refusal = _curator_profile_refusal(config, settings, profile_name, user_settings_file)
    effective_refusal = refusal or prior_refusal
    role_defaults.update(
        agent=CURATOR_PIPELINE_HARNESS,
        model=profile_name,
        effort=None,
        serviceTier=None,
        mode=None,
        featureValues={},
        available=(effective_refusal is None),
    )
    if effective_refusal is not None:
        role_defaults["refusal"] = effective_refusal
    else:
        role_defaults.pop("refusal", None)


def enrich_curator_launcher_options(
    config: McpRuntimeConfig,
    context: RoleLaunchContext,
    response: dict[str, Any] | None,
    *,
    paseo_error: str | None = None,
) -> dict[str, Any] | None:
    """Append synthetic ``curator-pipeline`` agent on ``role == 'curator'`` with Paseo-down fallback."""
    if context.role != "curator":
        return response
    settings = _load_curator_settings(config, context)
    pipeline_agent = build_curator_pipeline_agent_option(
        settings, paseo_available=(paseo_error is None)
    )
    decision = resolve_effective_curator_decision(config, context)
    user_settings_file = user_agentic_settings_path().as_posix()
    if response is None:
        return _paseo_down_options_fallback(
            settings, decision, pipeline_agent, user_settings_file, paseo_error
        )
    if pipeline_agent is not None:
        agents = [a for a in response.get("agents", []) if a.get("id") != CURATOR_PIPELINE_HARNESS]
        agents.append(pipeline_agent)
        response["agents"] = agents
    role_defaults = response.get("roleDefaults")
    if isinstance(role_defaults, dict):
        _apply_curator_defaults_override(
            config, settings, decision, role_defaults, user_settings_file
        )
    return response


def _should_use_pipeline_seat(
    config: McpRuntimeConfig,
    context: RoleLaunchContext,
    request: RoleDispatchRequest,
    decision: EffectiveCuratorDecision | None = None,
) -> bool:
    if context.role != "curator":
        return False
    effective = decision or resolve_effective_curator_decision(
        config, context, step_up=request.step_up, agent_override=request.agent_override
    )
    return effective.targets_pipeline


def request_targets_pipeline(
    config: McpRuntimeConfig,
    request: RoleDispatchRequest,
) -> bool:
    """Return True when a Curator start request targets ``curator-pipeline`` (level & step-up aware)."""
    from agents_remember.application.role_launch_context import (  # noqa: PLC0415
        resolve_role_launch_context,
    )
    from agents_remember.tasks.launch_review_read import (  # noqa: PLC0415
        tolerate_unreadable_review,
    )

    if request.role != "curator" or request.action != "start":
        return False
    try:
        with tolerate_unreadable_review():
            context = resolve_role_launch_context(config, request)
    except Exception:
        override = request.agent_override
        if override is not None and override.agent_id is not None:
            return override.agent_id == CURATOR_PIPELINE_HARNESS
        if request.step_up is not None:
            return False
        repo_id = request.task_document_ref.repository if request.task_document_ref else None
        scope = config.repositories.get(repo_id) if repo_id else None
        settings = load_agentic_settings(
            config.coordination_root, repo_root=scope.path if scope else None
        )
        return settings.resolved_role_knobs("curator", "leaf").harness == CURATOR_PIPELINE_HARNESS
    return resolve_effective_curator_decision(
        config, context, step_up=request.step_up, agent_override=request.agent_override
    ).targets_pipeline


@dataclass(frozen=True, slots=True)
class PipelineStartContext:
    """Bundled start arguments for guided-pipeline Curator dispatch."""

    started_by: Any
    held: bool
    path: Path
    request_digest: str


def _validate_pipeline_profile_for_start(
    config: McpRuntimeConfig,
    settings: AgenticSettings,
    context: RoleLaunchContext,
    request: RoleDispatchRequest,
) -> tuple[str, Any]:
    knobs = seat_launch_knobs(settings, context)
    override = request.agent_override
    explicit_model = override.model_id if override is not None else None
    configured_model = knobs.model if knobs.harness == CURATOR_PIPELINE_HARNESS else None
    try:
        profile_name = resolve_profile_name(
            settings.curator_pipeline,
            explicit_model if explicit_model is not None else configured_model,
            infer_sole=False,
        )
        profile = settings.curator_pipeline.profiles[profile_name]
        if profile.kind == "host_seat":
            err = host_seat_exclusion_error(profile_name, profile, config)
            if err is not None:
                raise CurationBackendError(err)
        if profile.max_context is None:
            raise CurationBackendError(f"Profile {profile_name!r} is missing maxContext.")
        overhead = profile.harness_overhead_tokens if profile.kind == "host_seat" else 0
        compute_prompt_budget(
            profile.max_context, profile.effective_max_tokens, overhead_tokens=overhead
        )
    except (CurationBackendError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return profile_name, profile


def _build_initial_pipeline_receipt(
    config: McpRuntimeConfig,
    context: RoleLaunchContext,
    request: RoleDispatchRequest,
    start_ctx: PipelineStartContext,
    profile_info: tuple[str, Any, Any],
) -> dict[str, Any]:
    profile_name, profile, contract = profile_info
    assert context.effective_task is not None
    report_path = pipeline_canonical_report_path(context, request.request_id)
    scratch_root = pipeline_scratch_dir(contract.worktree_group, request.request_id, 1).parent
    agent_id = str(uuid.uuid4())
    now = _now_iso()
    contract_path = contract.contract_path.resolve()
    observed_effort = pipeline_profile_observed_effort(profile)
    from agents_remember.cli.paseo_launch import (  # noqa: PLC0415
        agent_labels,
        agent_title,
        workspace_call,
        workspace_placement,
    )

    folder_str = contract.worktree_group.resolve().as_posix()
    launch_spec: dict[str, Any] = {
        "profileName": profile_name,
        "profileKind": profile.kind,
        "profileTarget": (
            profile.base_url if profile.kind == "openai_compatible" else profile.harness
        ),
        "profileModel": profile.model,
        **({"profileEffort": observed_effort} if observed_effort is not None else {}),
        "configPath": config.config_path.resolve().as_posix(),
        "contractPath": contract_path.as_posix(),
        "worktreeGroup": folder_str,
        "coordinationRoot": config.coordination_root.resolve().as_posix(),
        "repoId": contract.repo_name,
        "leafId": context.effective_task.document.id,
        "reportPath": report_path.as_posix(),
        "scratchRoot": scratch_root.as_posix(),
        "observerWorkspace": workspace_call(workspace_placement(context, folder_str)),
        "observerTitle": agent_title(context),
        "observerLabels": agent_labels(context, request.request_id),
    }
    return {
        "schema": "ar-role-execution/v1",
        "requestId": str(request.request_id),
        "role": "curator",
        "selection": selection_binding(request),
        "requestDigest": start_ctx.request_digest,
        "agentId": agent_id,
        "parentAgentId": start_ctx.started_by.agent_id
        if start_ctx.started_by is not None
        else None,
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
            "path": contract.worktree_group.resolve().as_posix(),
            "contractPath": contract_path.as_posix(),
            "lifecycleId": contract.lifecycle_id,
            "codeRoot": contract.code_worktree.resolve().as_posix(),
            "memoryRoot": contract.memory_worktree.resolve().as_posix(),
            "scratchRoot": scratch_root.as_posix(),
        },
        "report": {
            "path": report_path.as_posix(),
            "canonicalPath": report_path.as_posix(),
        },
        "choices": {
            "agent": {"value": CURATOR_PIPELINE_HARNESS, "source": "our settings"},
            "model": {"value": profile_name, "source": "our settings"},
        },
        "createdAt": now,
        "updatedAt": now,
    }


def _write_and_sync_pipeline_registry(
    config: McpRuntimeConfig, rpath: Path, data: dict[str, Any]
) -> None:
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    _write_receipt(rpath, data)
    if data.get("status") == "running":
        publish_receipt_role_agent(config, data)
    elif data.get("stopReason") == "spawn_failed":
        unpublish_receipt_role_agent(config, str(data.get("agentId") or ""))


def _launch_direct_pipeline_seat(
    path: Path,
    receipt: Mapping[str, Any],
    profile_name: str,
    intake_mode: str,
    write_receipt: Any,
) -> None:
    from agents_remember.cli.role_pipeline_notifications import (  # noqa: PLC0415
        FailureIntentSpec,
        attach_terminal_failure_intents,
        commit_and_notify_spawn_failure,
        register_pipeline_recovery_path,
        same_live_pipeline_execution,
    )
    from agents_remember.kernel.primitives.runtime_config import load_config  # noqa: PLC0415

    spec = (
        receipt.get("pipelineLaunchSpec")
        if isinstance(receipt.get("pipelineLaunchSpec"), Mapping)
        else {}
    )
    coord_raw = spec.get("coordinationRoot") if isinstance(spec, Mapping) else None
    if isinstance(coord_raw, str) and coord_raw:
        register_pipeline_recovery_path(Path(coord_raw), path, receipt)

    def _publish_identity(identity: dict[str, Any]) -> None:
        with exclusive_file_lock(path, "role execution receipt"):
            latest = json.loads(path.read_text(encoding="utf-8"))
            if not same_live_pipeline_execution(latest, receipt, require_starting=True):
                raise RuntimeError(
                    "Leaf seat closed, retired, or changed before PID publication; aborting release."
                )
            ts = _now_iso()
            latest["pipelineProcess"] = identity
            latest["status"] = "running"
            latest["startedAt"] = ts
            latest["updatedAt"] = ts
            latest["detail"] = f"Guided curation pipeline running ({profile_name}, {intake_mode})."
            apply_observed_pipeline_choices(latest)
            write_receipt(path, latest)

    try:
        spawn_pipeline_execution(path, publish_identity=_publish_identity)
    except Exception as error:
        detail = f"Failed to start detached guided curation worker: {error}"
        cfg_raw = spec.get("configPath") if isinstance(spec, Mapping) else None
        runtime = None
        if isinstance(cfg_raw, str) and cfg_raw and Path(cfg_raw).is_file():
            with contextlib.suppress(Exception):
                runtime = load_config(Path(cfg_raw))
        if runtime is not None:
            commit_and_notify_spawn_failure(runtime, path, receipt, detail=detail)
        else:
            with exclusive_file_lock(path, "role execution receipt"):
                if path.is_file():
                    latest = json.loads(path.read_text(encoding="utf-8"))
                    if same_live_pipeline_execution(latest, receipt, require_starting=True):
                        ts = _now_iso()
                        latest["status"] = "failed"
                        latest["stopReason"] = "spawn_failed"
                        latest["detail"] = detail
                        latest["updatedAt"] = ts
                        latest["terminalObservedAt"] = ts
                        latest["pipelineOutcome"] = {
                            "status": "failed",
                            "stopReason": "spawn_failed",
                            "detail": detail,
                            "computationOk": False,
                            "evidenceFlushed": False,
                            "innerSeatsArchived": True,
                            "handoffDelivered": False,
                            "pendingDelivery": None,
                        }
                        attach_terminal_failure_intents(
                            latest,
                            FailureIntentSpec(
                                stop_reason="spawn_failed",
                                internal_reason="spawn_failed",
                                last_stage="spawn",
                                detail=detail,
                            ),
                        )
                        write_receipt(path, latest)
        raise HTTPException(
            status_code=500, detail=f"Failed to start guided curation pipeline: {error}"
        ) from error


def _restore_unarchived_predecessor(
    receipt_path: Path, history_path: Path, prior_receipt: Mapping[str, Any]
) -> None:
    """Restore an incumbent receipt moved to history if host archive could not be confirmed."""
    with exclusive_file_lock(receipt_path, "role execution receipt"):
        if not receipt_path.is_file() and history_path.is_file():
            receipt_path.write_text(
                json.dumps(dict(prior_receipt), indent=2) + "\n", encoding="utf-8"
            )
            with contextlib.suppress(OSError):
                history_path.unlink()


def _archive_paseo_predecessor_on_host(
    config: McpRuntimeConfig,
    receipt_path: Path,
    history_path: Path,
    prior_receipt: Mapping[str, Any],
    pred_id: str,
) -> None:
    from agents_remember.errors import HostCallFailure  # noqa: PLC0415
    from agents_remember.models.host.port import host_port  # noqa: PLC0415

    try:
        reply = host_port().archive_seat(config, pred_id)
    except HostCallFailure as error:
        _restore_unarchived_predecessor(receipt_path, history_path, prior_receipt)
        raise HTTPException(
            status_code=502,
            detail=f"Could not archive replaced Paseo Curator {pred_id} before starting pipeline: {error}",
        ) from error
    if not (getattr(reply, "archived", False) is True or getattr(reply, "found", True) is False):
        _restore_unarchived_predecessor(receipt_path, history_path, prior_receipt)
        raise HTTPException(
            status_code=409,
            detail=(
                f"Replaced Paseo Curator {pred_id} could not be confirmed archived; "
                "refusing to start a second Curator on this leaf."
            ),
        )


def _settle_paseo_history_receipt(
    history_path: Path,
    prior_receipt: Mapping[str, Any],
    successor_request_id: str,
) -> None:
    from agents_remember.cli.role_held_store import (  # noqa: PLC0415
        held_seat_ref,
        settle_held_store,
    )
    from agents_remember.cli.role_launch_receipts import _read_receipt  # noqa: PLC0415

    hist_receipt = _read_receipt(history_path) if history_path.is_file() else None
    pending = hist_receipt.get("retireIntent") if isinstance(hist_receipt, dict) else None
    if isinstance(hist_receipt, dict) and isinstance(pending, dict):
        raw_caller_id = pending.get("callerAgentId")
        raw_repl = pending.get("replacementRequestId")
        intent = Retirement(
            str(pending.get("caller") or "the launcher"),
            raw_caller_id if isinstance(raw_caller_id, str) else None,
            str(pending.get("reason") or "replaced by guided-pipeline Curator"),
            str(pending.get("detail") or f"Replaced by {successor_request_id}"),
            raw_repl if isinstance(raw_repl, str) else successor_request_id,
        )
        settle_retirement(history_path, hist_receipt, intent, host_state="archived")
        return
    ref = held_seat_ref(history_path, hist_receipt or dict(prior_receipt))
    if ref is not None:
        with contextlib.suppress(Exception):
            settle_held_store(ref, host_state="archived")


def _settle_replaced_paseo_predecessor(
    config: McpRuntimeConfig,
    receipt_path: Path,
    prior_receipt: Mapping[str, Any],
    successor_request_id: str,
) -> None:
    """Archive a replaced live non-pipeline Paseo Curator and settle its history receipt."""
    from agents_remember.cli.role_pipeline_seat import is_guided_pipeline_receipt  # noqa: PLC0415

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
    _archive_paseo_predecessor_on_host(config, receipt_path, history_path, prior_receipt, pred_id)
    _settle_paseo_history_receipt(history_path, prior_receipt, successor_request_id)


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
    config: McpRuntimeConfig,
    context: RoleLaunchContext,
    start_ctx: PipelineStartContext,
) -> tuple[Any, str | None, dict[str, Any] | None]:
    workspace = _resolve_workspace(config, context)
    contract = load_contract(Path(workspace["contractPath"]).resolve())
    if contract.memory_worktree is None or not contract.memory_worktree.is_dir():
        raise HTTPException(
            status_code=409,
            detail="The leaf enclosure has no memory worktree for guided curation.",
        )
    if start_ctx.held:
        return contract, None, None
    intake_mode, intake_evidence = determine_direct_start_intake(
        config, context, contract, started_by=start_ctx.started_by
    )
    return contract, intake_mode, intake_evidence


def _apply_step_up_warning(receipt: dict[str, Any], effective: EffectiveCuratorDecision) -> None:
    step_warning = effective.selected_defaults.get("stepUpWarning")
    if isinstance(step_warning, str) and step_warning.strip():
        receipt["warning"] = step_warning.strip()


def _attach_direct_pipeline_observer(
    config: McpRuntimeConfig,
    receipt_path: Path,
    receipt: dict[str, Any],
    intake_mode: str,
) -> dict[str, Any]:
    from agents_remember.cli.role_pipeline_chat import (  # noqa: PLC0415
        ObserverAttachError,
        commit_observer_attachment_to_receipt,
        ensure_pipeline_observer,
    )
    from agents_remember.cli.role_pipeline_notifications import (  # noqa: PLC0415
        commit_and_notify_spawn_failure,
    )

    try:
        observer = ensure_pipeline_observer(config, receipt_path, receipt, intake_mode=intake_mode)
        return commit_observer_attachment_to_receipt(config, receipt_path, receipt, observer)
    except ObserverAttachError as error:
        commit_and_notify_spawn_failure(config, receipt_path, receipt, detail=str(error))
        raise HTTPException(status_code=502, detail=str(error)) from error


def start_pipeline_curator_execution(
    config: McpRuntimeConfig,
    context: RoleLaunchContext,
    request: RoleDispatchRequest,
    start_ctx: PipelineStartContext,
    *,
    decision: EffectiveCuratorDecision | None = None,
) -> JSONResponse | None:
    """Start or reserve a guided-pipeline Curator seat if resolved harness is ``curator-pipeline``."""
    from agents_remember.cli.role_launch_receipts import (  # noqa: PLC0415
        _public_execution,
        _read_receipt,
    )
    from agents_remember.cli.role_receipt_files import _create_receipt  # noqa: PLC0415

    if context.role != "curator":
        return None
    effective = decision or resolve_effective_curator_decision(
        config, context, step_up=request.step_up, agent_override=request.agent_override
    )
    if not effective.targets_pipeline:
        return None
    settings = _load_curator_settings(config, context)
    if context.effective_task is None:
        raise HTTPException(
            status_code=409,
            detail="Guided curation pipeline Curator requires a leaf task selection.",
        )
    profile_name, profile = _validate_pipeline_profile_for_start(config, settings, context, request)
    existing = _read_receipt(start_ctx.path)
    if existing is not None and existing.get("requestId") == str(request.request_id):
        replayed = _reconcile_pipeline_predecessor(config, request, start_ctx, existing)
        if replayed is not None:
            return replayed
    contract, intake_mode, intake_evidence = _prepare_pipeline_start_inputs(
        config, context, start_ctx
    )
    reconciled = _reconcile_pipeline_predecessor(config, request, start_ctx, existing)
    if reconciled is not None:
        return reconciled
    receipt = _build_initial_pipeline_receipt(
        config, context, request, start_ctx, (profile_name, profile, contract)
    )
    _apply_step_up_warning(receipt, effective)
    if start_ctx.held:
        receipt["status"] = "held"
        receipt["heldSeat"] = True
        receipt["execution"] = {}
        receipt["detail"] = (
            f"Guided-pipeline Curator reserved (held, profile={profile_name}); "
            "waiting for checked Reviewer code PASS intake."
        )
        if not _create_receipt(start_ctx.path, receipt):
            raise HTTPException(
                status_code=409,
                detail="Another launch of this AR role selection started at the same moment.",
            )
        publish_receipt_role_agent(config, receipt)
        return JSONResponse(_public_execution(receipt))
    assert intake_mode is not None and intake_evidence is not None
    receipt["status"] = "starting"
    receipt["startingAt"] = receipt.get("updatedAt") or _now_iso()
    receipt["heldSeat"] = False
    receipt["intakeMode"] = intake_mode
    receipt["intakeEvidence"] = intake_evidence
    receipt["execution"] = {"kind": GUIDED_PIPELINE_EXECUTION_KIND, "agentId": receipt["agentId"]}
    receipt["detail"] = f"Starting guided curation pipeline ({profile_name}, {intake_mode})."
    if not _create_receipt(start_ctx.path, receipt):
        raise HTTPException(
            status_code=409,
            detail="Another launch of this AR role selection started at the same moment.",
        )
    publish_receipt_role_agent(config, receipt)
    receipt = _attach_direct_pipeline_observer(config, start_ctx.path, receipt, intake_mode)
    _launch_direct_pipeline_seat(
        start_ctx.path,
        receipt,
        profile_name,
        intake_mode,
        lambda rpath, data: _write_and_sync_pipeline_registry(config, rpath, data),
    )
    return JSONResponse(_public_execution(_read_receipt(start_ctx.path) or receipt))


def _ensure_pipeline_stopped_for_replacement(
    current: dict[str, Any], holder: str, _status: str, interrupt_turn: bool
) -> None:
    liveness = pipeline_process_liveness(current)
    if liveness == "alive" and not interrupt_turn:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Guided-pipeline Curator agent {holder} is currently running; pass "
                "replaces_interrupt_turn=True to stop and replace it."
            ),
        )
    if liveness == "alive":
        if stop_pipeline_process(current.get("pipelineProcess")) != "exited":
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Could not confirm exit of guided-pipeline Curator agent {holder}; "
                    "nothing was replaced."
                ),
            )
    elif liveness == "unknown":
        raise HTTPException(
            status_code=409,
            detail=(
                f"Process liveness for guided-pipeline Curator agent {holder} is unreadable; "
                "refusing replacement until process state can be verified."
            ),
        )


def _validate_pipeline_replacement_request(
    current: dict[str, Any], holder: str, status: str, replaces_agent_id: str | None
) -> None:
    if status == "starting":
        raise HTTPException(
            status_code=409,
            detail=(
                f"A guided-pipeline launch of this leaf seat is still starting (request "
                f"{current.get('requestId')}); nothing was started or archived."
            ),
        )
    if replaces_agent_id is None:
        owner = current.get("parentAgentId")
        started = f"agent {owner}" if isinstance(owner, str) and owner else "the launcher"
        raise HTTPException(
            status_code=409,
            detail=(
                f"This leaf Curator seat is held by guided-pipeline agent {holder} "
                f"(status {status!r}, started by {started}). Terminal and active pipeline seats "
                "hold occupancy until retired or explicitly replaced with replacesAgentId."
            ),
        )
    if replaces_agent_id != holder:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Agent {replaces_agent_id} holds no seat of this leaf selection; "
                f"its holder is agent {holder}. Nothing was archived."
            ),
        )


def _verify_pipeline_replacement_clear(
    config: McpRuntimeConfig, path: Path, current: Mapping[str, Any], holder: str
) -> None:
    inner = settle_pipeline_inner_seats(config, path)
    if inner.owed:
        owed_ids = ", ".join(item["agentId"] for item in inner.owed)
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot replace guided-pipeline Curator {holder} while inner Cloud seats remain "
                f"owed archival ({owed_ids})."
            ),
        )
    from agents_remember.cli.role_pipeline_chat import (  # noqa: PLC0415
        settle_outer_observer_seat,
    )

    outer_owed = settle_outer_observer_seat(config, path, current)
    if outer_owed is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot replace guided-pipeline Curator {holder}: {outer_owed}",
        )
    memory_root_raw = (current.get("workspace") or {}).get("memoryRoot")
    if isinstance(memory_root_raw, str) and memory_root_raw:
        from agents_remember.application.curation_pipeline.lease import (  # noqa: PLC0415
            acquire_curation_writer_lease,
        )

        lease = acquire_curation_writer_lease(config.coordination_root, Path(memory_root_raw))
        if lease is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Cannot replace guided-pipeline Curator {holder} while the leaf memory "
                    "writer lease is held."
                ),
            )
        lease.close()


def reconcile_pipeline_leaf_occupancy(
    config: McpRuntimeConfig,
    path: Path,
    current: dict[str, Any],
    replacement: Any,
) -> None:
    """Enforce leaf occupancy & explicit replacement for guided-pipeline Curator seats."""
    from agents_remember.cli.role_launch_liveness import (  # noqa: PLC0415
        _replacement_caller,
        _replacement_intent,
        _replacement_receipt,
    )
    from agents_remember.cli.role_launch_receipts import (  # noqa: PLC0415
        _archive_receipt,
        _leaf_is_closing,
        _write_receipt,
    )

    if (
        isinstance(current.get("retiredBy"), dict)
        or _leaf_is_closing(current)
        or str(current.get("status")) == "rejected"
    ):
        if isinstance(current.get("retiredBy"), dict) or str(current.get("status")) == "rejected":
            unpublish_receipt_role_agent(config, str(current.get("agentId") or ""))
        _archive_receipt(path, current)
        return None
    if str(current.get("status")) in {"starting", "running"}:
        current = reconcile_running_pipeline_receipt(path, current)
    holder = str(current.get("agentId") or "")
    status = str(current.get("status") or "")
    _validate_pipeline_replacement_request(current, holder, status, replacement.replaces_agent_id)
    caller = _replacement_caller(config, current, holder, replacement)
    _ensure_pipeline_stopped_for_replacement(
        current, holder, status, bool(replacement.interrupt_turn)
    )
    _verify_pipeline_replacement_clear(config, path, current, holder)
    with exclusive_file_lock(path, "role execution receipt"):
        intent: Retirement = _replacement_intent(caller, replacement)
        update = hold_retirement(path, current, intent)
        current = _replacement_receipt(update)
        if update.state == "held" and "replaceAuthorizedAt" not in current:
            current["replaceAuthorizedBy"] = caller
            current["replaceAuthorizedAt"] = current["retireIntent"]["at"]
            _write_receipt(path, current)
        if pipeline_process_liveness(current) != "dead":
            _ensure_pipeline_stopped_for_replacement(
                current, holder, str(current.get("status") or ""), bool(replacement.interrupt_turn)
            )
        settled = settle_retirement(path, current, intent)
        if settled.state in {"recorded", "already-retired"}:
            current = settled.receipt
            unpublish_receipt_role_agent(config, holder)
        from agents_remember.cli.role_pipeline_notifications import (  # noqa: PLC0415
            forget_pipeline_recovery_path,
            suppress_pending_deliveries_for_replacement,
        )

        suppress_pending_deliveries_for_replacement(current)
        _write_receipt(path, current)
        _archive_receipt(path, current)
    forget_pipeline_recovery_path(config.coordination_root, path)
    return None


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


__all__ = [
    "EffectiveCuratorDecision",
    "PipelineStartContext",
    "enrich_curator_launcher_options",
    "reconcile_pipeline_leaf_occupancy",
    "request_targets_pipeline",
    "resolve_effective_curator_decision",
    "resolve_pipeline_choice",
    "start_pipeline_curator_execution",
]
