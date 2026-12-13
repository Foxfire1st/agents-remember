"""Exact profile resolution and read-only pre-flight checks for guided curation profiles.

Enforces exact profile ID matching across CLI, defaults, and dashboard, validates the Claude-only
``host_seat`` serverExclusion boundary on pinned Paseo 0.17.4 before any mutation, checks
``prompt_budget()``, and probes backend reachability for ``agents-remember curate --check``.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from agents_remember.application import agent_binding
from agents_remember.application.curation_pipeline.backends.token_gate import compute_prompt_budget
from agents_remember.errors import CurationBackendError, HostCallFailure
from agents_remember.kernel.agentic_settings import (
    AgenticSettings,
    CuratorProfileSettings,
    KernelCuratorPipelineSettings,
)
from agents_remember.kernel.primitives.paseo_host_contract import PASEO_VERSION
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import (
    HostPort,
    SeatChoices,
    SeatLaunch,
    WorkspacePlacement,
    host_port,
)

SUPPORTED_HOST_SEAT_HARNESS = "claude"
_PREFLIGHT_TIMEOUT_SECONDS = 10.0


def pinned_paseo_version() -> str:
    """Return the pinned Paseo version declared in ``package_data/paseo_host/contract.json``."""
    return PASEO_VERSION


def non_claude_host_seat_reason(profile_name: str, harness: str) -> str:
    """Actionable refusal naming the Claude-only boundary on the pinned Paseo host."""
    version = pinned_paseo_version()
    return (
        f"host_seat curation profile {profile_name!r} uses harness {harness!r}, which is "
        f"unsupported on pinned Paseo {version}: per-launch MCP serverExclusion is verified for "
        f"harness {SUPPORTED_HOST_SEAT_HARNESS!r} only (Codex, ACP harnesses, and Pi stay "
        f"fail-closed). Configure harness {SUPPORTED_HOST_SEAT_HARNESS!r} or an "
        f"openai_compatible profile in user settings."
    )


def resolve_profile_name(
    pipeline: KernelCuratorPipelineSettings,
    explicit_name: str | None = None,
    *,
    infer_sole: bool = False,
) -> str:
    """Resolve one exact profile ID from ``pipeline.profiles`` with zero fuzzy matching."""
    if explicit_name is not None:
        if explicit_name not in pipeline.profiles:
            known = ", ".join(sorted(pipeline.profiles)) or "(no profiles)"
            raise CurationBackendError(
                f"orchestration.curatorPipeline has no profile {explicit_name!r} "
                f"(exact profile ID match required); known: {known}"
            )
        return explicit_name
    if pipeline.default_profile is not None:
        if pipeline.default_profile not in pipeline.profiles:
            known = ", ".join(sorted(pipeline.profiles)) or "(no profiles)"
            raise CurationBackendError(
                f"orchestration.curatorPipeline.defaultProfile {pipeline.default_profile!r} "
                f"is not in profiles; known: {known}"
            )
        return pipeline.default_profile
    if infer_sole and len(pipeline.profiles) == 1:
        return next(iter(pipeline.profiles))
    known = ", ".join(sorted(pipeline.profiles)) or "(no profiles)"
    raise CurationBackendError(
        "no curated-pipeline profile was named and orchestration.curatorPipeline has no "
        f"defaultProfile; name an exact profile ID ({known}) or set defaultProfile in user settings"
    )


def host_seat_exclusion_error(
    profile_name: str,
    profile: CuratorProfileSettings,
    config: McpRuntimeConfig,
    *,
    host: HostPort | None = None,
) -> str | None:
    """Return an actionable error string if a ``host_seat`` profile fails Claude/exclusion check."""
    harness = profile.harness or ""
    if harness != SUPPORTED_HOST_SEAT_HARNESS:
        return non_claude_host_seat_reason(profile_name, harness)
    bound_host = host if host is not None else host_port()
    denied = tuple(
        dict.fromkeys(
            [*bound_host.host_denied_tools(config, harness), agent_binding.other_product_rule()]
        )
    )
    probe_launch = SeatLaunch(
        agent_id=str(uuid.uuid4()),
        request_id=str(uuid.uuid4()),
        role="curator",
        provider=harness,
        title="curated pipeline preflight",
        labels={"ar-curation-pipeline": "preflight"},
        recovery_note="preflight",
        prompt=None,
        tool_server=None,
        placement=WorkspacePlacement(folder=Path("/tmp").as_posix()),
        choices=SeatChoices(model=profile.model, effort=profile.effort),
        host_denied_tools=denied,
    )
    call = bound_host.build_launch(probe_launch)
    record = call.get("serverExclusion")
    if record is None or not bound_host.keeps_tool_copy_out(record):
        return (
            f"host_seat curation profile {profile_name!r} failed serverExclusion verification "
            f"for harness {harness!r} on pinned Paseo {pinned_paseo_version()}; ambient AR "
            f"tools would not be excluded."
        )
    return None


def verify_host_seat_preflight(
    profile_name: str,
    profile: CuratorProfileSettings,
    config: McpRuntimeConfig,
    *,
    host: HostPort | None = None,
) -> None:
    """Fail closed before any seat or memory mutation if ``host_seat`` lacks Claude exclusion."""
    error = host_seat_exclusion_error(profile_name, profile, config, host=host)
    if error is not None:
        raise CurationBackendError(error)


def _profile_prompt_budget(profile_name: str, profile: CuratorProfileSettings) -> int:
    if profile.max_context is None:
        raise CurationBackendError(
            f"orchestration.curatorPipeline.profiles.{profile_name} is missing maxContext"
        )
    overhead = profile.harness_overhead_tokens if profile.kind == "host_seat" else 0
    return compute_prompt_budget(
        profile.max_context,
        profile.max_tokens,
        overhead_tokens=overhead,
    )


def _probe_openai_endpoint(
    profile: CuratorProfileSettings,
    *,
    http_get: Callable[[str, dict[str, str], float], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    headers: dict[str, str] = {}
    api_key = ""
    if profile.api_key_env:
        api_key = os.environ.get(profile.api_key_env, "")
        if not api_key:
            return {
                "ok": False,
                "reason": "missing_api_key",
                "detail": (
                    f"environment variable {profile.api_key_env!r} is unset or empty; "
                    "export it before running guided curation"
                ),
            }
        headers["Authorization"] = f"Bearer {api_key}"
    base_url = (profile.base_url or "").rstrip("/")
    url = f"{base_url}/models"
    timeout = min(float(profile.timeout_seconds), _PREFLIGHT_TIMEOUT_SECONDS)
    try:
        if http_get is not None:
            status_code, body = http_get(url, headers, timeout)
        else:
            with httpx.Client(timeout=timeout) as client:
                response = client.get(url, headers=headers)
                status_code = response.status_code
                body = response.text[:200]
    except Exception as error:
        text = str(error)
        if api_key:
            text = text.replace(api_key, "[REDACTED]")
        return {"ok": False, "url": url, "reason": "unreachable", "detail": text}
    if 200 <= status_code < 300:
        return {"ok": True, "url": url, "statusCode": status_code}
    if api_key:
        body = body.replace(api_key, "[REDACTED]")
    return {
        "ok": False,
        "url": url,
        "statusCode": status_code,
        "reason": "http_error",
        "detail": f"HTTP {status_code}: {body.strip()}",
    }


def _probe_host_seat_runtime(
    profile_name: str,
    profile: CuratorProfileSettings,
    config: McpRuntimeConfig,
    *,
    host: HostPort | None = None,
) -> dict[str, Any]:
    bound_host = host if host is not None else host_port()
    runtime = bound_host.configured_host(config)
    if runtime is None:
        return {
            "ok": False,
            "reason": "paseo_not_configured",
            "detail": (
                f"host_seat profile {profile_name!r} requires a configured Paseo runtime; "
                "no Paseo runtime is configured in user settings"
            ),
        }
    try:
        profiles_read = bound_host.read_role_profiles(config)
    except HostCallFailure as error:
        return {
            "ok": False,
            "reason": "paseo_unreachable",
            "detail": f"Paseo runtime is unreachable: {error}",
        }
    return {
        "ok": True,
        "harness": profile.harness,
        "paseoVersion": pinned_paseo_version(),
        "serverExclusionVerified": True,
        "hostProfilesRead": len(profiles_read.profiles),
    }


def run_profile_preflight(
    settings: AgenticSettings,
    config: McpRuntimeConfig,
    profile_name: str | None = None,
    *,
    host: HostPort | None = None,
    http_get: Callable[[str, dict[str, str], float], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Run read-only pre-flight validation for ``agents-remember curate --check``."""
    resolved_name = resolve_profile_name(settings.curator_pipeline, profile_name, infer_sole=False)
    profile = settings.curator_pipeline.profiles[resolved_name]
    budget = _profile_prompt_budget(resolved_name, profile)
    checks: dict[str, Any] = {
        "userSettingsSources": [path.as_posix() for path in settings.sources],
        "promptBudget": {"ok": True, "tokens": budget, "maxContext": profile.max_context},
    }
    if profile.kind == "host_seat":
        verify_host_seat_preflight(resolved_name, profile, config, host=host)
        checks["serverExclusion"] = {
            "ok": True,
            "harness": profile.harness,
            "paseoVersion": pinned_paseo_version(),
        }
        reachability = _probe_host_seat_runtime(resolved_name, profile, config, host=host)
        checks["hostRuntime"] = reachability
        ok = bool(reachability.get("ok"))
    elif profile.kind == "openai_compatible":
        reachability = _probe_openai_endpoint(profile, http_get=http_get)
        checks["endpoint"] = reachability
        ok = bool(reachability.get("ok"))
    else:
        raise CurationBackendError(
            f"orchestration.curatorPipeline.profiles.{resolved_name}.kind is {profile.kind!r}; "
            "supported kinds are host_seat and openai_compatible"
        )
    return {
        "schema": "ar-curate-check/v1",
        "ok": ok,
        "profile": resolved_name,
        "kind": profile.kind,
        "promptBudget": budget,
        "checks": checks,
        **({} if ok else {"detail": reachability.get("detail", "Pre-flight check failed.")}),
    }


__all__ = [
    "SUPPORTED_HOST_SEAT_HARNESS",
    "host_seat_exclusion_error",
    "non_claude_host_seat_reason",
    "pinned_paseo_version",
    "resolve_profile_name",
    "run_profile_preflight",
    "verify_host_seat_preflight",
]
