"""Curator pipeline catalog options, choice resolution, and step-up target classification.

Resolves ``curator-pipeline`` harness/profile choices with override isolation, enriches Curator
launcher options (including Paseo-down local fallback), and determines whether a start request
targets the guided pipeline while honoring step-up precedence.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from agents_remember.application.curation_pipeline.backends import preflight
from agents_remember.application.curation_pipeline.backends.token_gate import compute_prompt_budget
from agents_remember.application.role_launch_context import RoleLaunchContext
from agents_remember.cli.pipeline.seat_store import PipelineError
from agents_remember.errors import CurationBackendError
from agents_remember.kernel._agentic_settings_core import CURATOR_PIPELINE_HARNESS
from agents_remember.kernel.agentic_settings import (
    AgenticSettings,
    CuratorProfileSettings,
    load_agentic_settings,
    user_agentic_settings_path,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.role_launcher import RoleAgentOverride, RoleDispatchRequest


@dataclass(frozen=True, slots=True)
class EffectiveCuratorDecision:
    """Single effective Curator launch classification shared across dispatch and options seams."""

    selected_defaults: dict[str, Any]
    effective_agent: str | None
    targets_pipeline: bool


def load_curator_settings(config: McpRuntimeConfig, context: RoleLaunchContext) -> AgenticSettings:
    """Load merged agentic settings scoped to the selected task repository when available."""
    repo = context.effective_task.ref.repository if context.effective_task else None
    scope = config.repositories.get(repo) if repo else None
    return load_agentic_settings(config.coordination_root, repo_root=scope.path if scope else None)


def profile_validation_error(
    config: McpRuntimeConfig, profile_name: str, profile: CuratorProfileSettings
) -> str | None:
    """Return a refusal message when ``profile`` cannot run on this host, else ``None``."""
    if profile.kind == "host_seat":
        err = preflight.host_seat_exclusion_error(profile_name, profile, config)
        if err is not None:
            return err
    if profile.max_context is None:
        return f"Profile {profile_name!r} is missing maxContext."
    overhead = profile.harness_overhead_tokens if profile.kind == "host_seat" else 0
    try:
        compute_prompt_budget(
            profile.max_context, profile.effective_max_tokens, overhead_tokens=overhead
        )
    except ValueError as error:
        return str(error)
    return None


def resolve_pipeline_choice(
    config: McpRuntimeConfig, defaults: Mapping[str, Any], call: Mapping[str, Any]
) -> tuple[str, dict[str, Any]] | None:
    """Resolve ``curator-pipeline`` selection with strict override isolation, or return ``None``."""
    call_agent, settings_agent = call.get("agentId"), defaults.get("agent")
    if (call_agent if call_agent is not None else settings_agent) != CURATOR_PIPELINE_HARNESS:
        return None
    if defaults.get("role") != "curator":
        raise PipelineError(
            f"{CURATOR_PIPELINE_HARNESS!r} is admitted only for role 'curator', not "
            f"{defaults.get('role')!r}."
        )
    settings = load_agentic_settings(config.coordination_root)
    explicit_model = call.get("modelId")
    configured_model = defaults.get("model") if settings_agent == CURATOR_PIPELINE_HARNESS else None
    try:
        profile_name = preflight.resolve_profile_name(
            settings.curator_pipeline,
            explicit_model if explicit_model is not None else configured_model,
            infer_sole=False,
        )
    except CurationBackendError as error:
        raise PipelineError(str(error)) from error
    err = profile_validation_error(
        config, profile_name, settings.curator_pipeline.profiles[profile_name]
    )
    if err is not None:
        raise PipelineError(err)
    agent_src = "start call" if call_agent == CURATOR_PIPELINE_HARNESS else "our settings"
    model_src = (
        "start call"
        if explicit_model is not None
        else ("our settings" if configured_model is not None else "curatorPipeline.defaultProfile")
    )
    na = {"value": None, "source": "not applicable"}
    choices: dict[str, Any] = {
        "agent": {"value": CURATOR_PIPELINE_HARNESS, "source": agent_src},
        "model": {"value": profile_name, "source": model_src},
        "effort": dict(na),
        "serviceTier": dict(na),
        "mode": dict(na),
        "featureValues": {},
        "notes": dict(na),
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


def resolve_effective_curator_decision(
    config: McpRuntimeConfig,
    context: RoleLaunchContext,
    *,
    step_up: str | None = None,
    agent_override: RoleAgentOverride | None = None,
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


def _profile_model_option(
    name: str, profile: CuratorProfileSettings, *, is_default: bool, paseo_available: bool
) -> dict[str, Any]:
    kind_tag = "local" if profile.kind == "openai_compatible" else f"host:{profile.harness}"
    available, reason = True, None
    if profile.kind == "host_seat":
        if profile.harness != preflight.SUPPORTED_HOST_SEAT_HARNESS:
            available = False
            reason = preflight.unsupported_host_seat_reason(name, profile.harness or "")
        elif not paseo_available:
            available = False
            reason = (
                f"Paseo runtime is unreachable (pinned {preflight.pinned_paseo_version()}); "
                f"host_seat profile {name!r} is unavailable until Paseo responds."
            )
    option: dict[str, Any] = {
        "id": name,
        "label": f"{name} ({kind_tag})",
        "efforts": [],
        "defaultEffort": None,
        "isDefault": is_default,
        "serviceTiers": [],
        "features": [],
        "available": available,
    }
    if reason is not None:
        option["unavailableReason"] = reason
    return option


def build_curator_pipeline_agent_option(
    settings: AgenticSettings, *, paseo_available: bool = True
) -> dict[str, Any] | None:
    """Build synthetic ``curator-pipeline`` catalog agent option for ``role == 'curator'``."""
    profiles = settings.curator_pipeline.profiles
    if not profiles:
        return None
    default_profile = settings.curator_pipeline.default_profile
    return {
        "id": CURATOR_PIPELINE_HARNESS,
        "label": "Guided pipeline",
        "modelsKnown": True,
        "modesKnown": True,
        "acceptsToolServers": False,
        "modes": [],
        "models": [
            _profile_model_option(
                name,
                profiles[name],
                is_default=(name == default_profile),
                paseo_available=paseo_available,
            )
            for name in sorted(profiles)
        ],
    }


def pipeline_model_options_payload(
    agent_id: str = "curator-pipeline", model_id: str = ""
) -> dict[str, Any]:
    """Exact ``launcher_model_options`` short-circuit shape for ``curator-pipeline``."""
    fresh = {"source": "fresh", "readAt": None}
    return {
        "agentId": agent_id,
        "modelId": model_id,
        "efforts": [],
        "defaultEffort": None,
        "serviceTiers": [],
        "serviceTierError": None,
        "features": [],
        "discovery": {"features": dict(fresh), "serviceTiers": dict(fresh)},
    }


def _paseo_down_options_fallback(
    settings: AgenticSettings,
    decision: EffectiveCuratorDecision,
    pipeline_agent: dict[str, Any] | None,
    user_settings_file: str,
    paseo_error: str | None,
) -> dict[str, Any] | None:
    profiles = settings.curator_pipeline.profiles
    if pipeline_agent is None or not any(p.kind == "openai_compatible" for p in profiles.values()):
        return None
    cfg_agent = decision.effective_agent
    cfg_model = decision.selected_defaults.get("model")
    if decision.targets_pipeline:
        default_agent: str | None = CURATOR_PIPELINE_HARNESS
        default_model: str | None = cfg_model or settings.curator_pipeline.default_profile
        available = bool(
            default_model
            and default_model in profiles
            and profiles[default_model].kind == "openai_compatible"
        )
        refusal_msg = (
            None
            if available
            else (
                f"Paseo runtime is unreachable ({paseo_error}); select a local "
                "openai_compatible profile instead of substituting automatically."
            )
        )
    else:
        default_agent, default_model, available = cfg_agent, cfg_model, False
        refusal_msg = (
            f"Paseo runtime is unreachable ({paseo_error}); your configured interactive Curator "
            f"({default_agent or 'default'}) is unavailable. Explicitly select 'Guided pipeline' "
            "with a local openai_compatible profile to run without Paseo."
        )
    role_defaults: dict[str, Any] = {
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
    }
    if refusal_msg is not None:
        role_defaults["refusal"] = refusal_msg
    return {
        "roleDefaults": role_defaults,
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


def _apply_curator_defaults_override(
    config: McpRuntimeConfig,
    settings: AgenticSettings,
    decision: EffectiveCuratorDecision,
    role_defaults: dict[str, Any],
    user_settings_file: str,
) -> None:
    role_defaults["settingsPath"] = user_settings_file
    if not decision.targets_pipeline:
        return
    configured_model = decision.selected_defaults.get("model")
    profile_name = configured_model or settings.curator_pipeline.default_profile
    profile = settings.curator_pipeline.profiles.get(profile_name) if profile_name else None
    refusal = (
        f"Configured curator-pipeline profile {profile_name!r} is not defined in "
        f"{user_settings_file}."
        if profile is None
        else profile_validation_error(config, profile_name or "", profile)
    )
    prior_refusal = (
        str(role_defaults["refusal"])
        if role_defaults.get("available") is False and role_defaults.get("refusal")
        else None
    )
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
    settings = load_curator_settings(config, context)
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
        response["agents"] = [
            *(a for a in response.get("agents", []) if a.get("id") != CURATOR_PIPELINE_HARNESS),
            pipeline_agent,
        ]
    if isinstance(role_defaults := response.get("roleDefaults"), dict):
        _apply_curator_defaults_override(
            config, settings, decision, role_defaults, user_settings_file
        )
    return response


def request_targets_pipeline(config: McpRuntimeConfig, request: RoleDispatchRequest) -> bool:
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
        if request.agent_override is not None and request.agent_override.agent_id is not None:
            return request.agent_override.agent_id == CURATOR_PIPELINE_HARNESS
        if request.step_up is not None:
            return False
        repo = request.task_document_ref.repository if request.task_document_ref else None
        scope = config.repositories.get(repo) if repo else None
        settings = load_agentic_settings(
            config.coordination_root, repo_root=scope.path if scope else None
        )
        return settings.resolved_role_knobs("curator", "leaf").harness == CURATOR_PIPELINE_HARNESS
    return resolve_effective_curator_decision(
        config, context, step_up=request.step_up, agent_override=request.agent_override
    ).targets_pipeline


__all__ = [
    "EffectiveCuratorDecision",
    "build_curator_pipeline_agent_option",
    "enrich_curator_launcher_options",
    "load_curator_settings",
    "pipeline_model_options_payload",
    "profile_validation_error",
    "request_targets_pipeline",
    "resolve_effective_curator_decision",
    "resolve_pipeline_choice",
]
