"""Exact profile resolution and read-only pre-flight checks for guided curation profiles.

Enforces exact profile ID matching across CLI, defaults, and dashboard, validates the Claude-only
``host_seat`` serverExclusion boundary on pinned Paseo 0.17.4 before any mutation, checks
``prompt_budget()``, and probes backend reachability for ``agents-remember curate --check``.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from agents_remember.application import agent_binding
from agents_remember.application.curation_pipeline.backends.json_extract import extract_json
from agents_remember.application.curation_pipeline.backends.openai_compat import (
    is_context_length_error_body,
    is_schema_rejection_error_body,
)
from agents_remember.application.curation_pipeline.backends.token_gate import compute_prompt_budget
from agents_remember.errors import CurationBackendError, HostCallFailure
from agents_remember.kernel._agentic_settings_core import STRUCTURED_OUTPUT_MODES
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
_STRUCTURED_PROBE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
}
type _HttpPostFn = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, str]]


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
        profile.effective_max_tokens,
        overhead_tokens=overhead,
    )


def _redact_and_clip(text: str, api_key: str | None, limit: int = 200) -> str:
    """Redact full ``api_key`` before slicing to ``limit`` so keys crossing the cut never leak."""
    redacted = text.replace(api_key, "[REDACTED]") if api_key else text
    return redacted.strip()[:limit]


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
                body = response.text
    except (httpx.HTTPError, OSError, ValueError) as error:
        return {
            "ok": False,
            "url": url,
            "reason": "unreachable",
            "detail": _redact_and_clip(str(error), api_key),
        }
    if 200 <= status_code < 300:
        return {"ok": True, "url": url, "statusCode": status_code}
    return {
        "ok": False,
        "url": url,
        "statusCode": status_code,
        "reason": "http_error",
        "detail": f"HTTP {status_code}: {_redact_and_clip(body, api_key)}",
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


def _probe_structured_post(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: float,
    *,
    http_post: _HttpPostFn | None = None,
) -> tuple[int, str]:
    if http_post is not None:
        return http_post(url, headers, payload, timeout)
    with httpx.Client(timeout=timeout) as client:
        response = client.post(url, headers=headers, json=payload)
        return response.status_code, response.text


def _validate_probe_content(
    content: str,
    api_key: str,
) -> tuple[bool, str | None, str | None]:
    safe_content = content.replace(api_key, "[REDACTED]") if api_key else content
    extraction = extract_json(safe_content)
    if not extraction.valid or not isinstance(extraction.value, dict):
        detail_msg = _redact_and_clip(extraction.error_detail or safe_content, api_key)
        return (
            False,
            "invalid_structured_response",
            f"HTTP 200 structured probe content is not a valid JSON object: {detail_msg}",
        )
    if extraction.value.get("ok") is not True:
        detail_msg = _redact_and_clip(safe_content, api_key)
        return (
            False,
            "invalid_structured_response",
            f'HTTP 200 structured probe did not return {{"ok": true}}: {detail_msg}',
        )
    return True, None, None


def _validate_probe_choice(
    parsed: dict[str, Any],
    api_key: str,
) -> tuple[bool, str | None, str | None]:
    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return (
            False,
            "invalid_structured_response",
            "HTTP 200 response missing choices[0] completion object",
        )
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        return (
            False,
            "invalid_structured_response",
            "HTTP 200 response missing choices[0].message object",
        )
    if choice.get("finish_reason") == "length":
        return (
            False,
            "reasoning_exhausted_tokens",
            "HTTP 200 structured probe exhausted token budget (finish_reason=length)",
        )
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        return (
            False,
            "invalid_structured_response",
            "HTTP 200 structured probe returned empty choices[0].message.content",
        )
    return _validate_probe_content(content, api_key)


def _validate_structured_probe_response(
    status: int,
    body: str,
    api_key: str,
) -> tuple[bool, str | None, str | None]:
    """Validate that a structured probe returned HTTP 200 with a parseable JSON-object reply."""
    if status != 200:
        if 200 <= status < 300:
            return (
                False,
                "invalid_structured_response",
                f"HTTP {status}: expected HTTP 200 chat completion JSON",
            )
        if status == 400:
            reason = (
                "prompt_budget_exceeded"
                if is_context_length_error_body(body)
                else "structured_output_unsupported"
            )
        else:
            reason = "http_error"
        return False, reason, f"HTTP {status}: {_redact_and_clip(body, api_key)}"
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return (
            False,
            "invalid_structured_response",
            f"HTTP 200 response is not valid JSON: {_redact_and_clip(body, api_key)}",
        )
    if not isinstance(parsed, dict):
        return False, "invalid_structured_response", "HTTP 200 response is not a JSON object"
    return _validate_probe_choice(parsed, api_key)


def _structured_probe_payload(profile: CuratorProfileSettings, mode: str) -> dict[str, Any]:
    fmt: dict[str, Any] = (
        {
            "type": "json_schema",
            "json_schema": {
                "name": "ar_preflight_probe",
                "strict": False,
                "schema": _STRUCTURED_PROBE_SCHEMA,
            },
        }
        if mode == "json_schema"
        else {"type": "json_object"}
    )
    return {
        **dict(profile.extra_body),
        "model": profile.model,
        "messages": [{"role": "user", "content": 'Reply with JSON {"ok": true}.'}],
        "temperature": 0.0,
        "max_tokens": min(1024, profile.effective_max_tokens),
        "response_format": fmt,
    }


def _probe_structured_fallback(
    profile: CuratorProfileSettings,
    headers: dict[str, str],
    api_key: str,
    *,
    http_post: _HttpPostFn | None = None,
) -> dict[str, Any]:
    url = f"{(profile.base_url or '').rstrip('/')}/chat/completions"
    timeout = min(float(profile.timeout_seconds), _PREFLIGHT_TIMEOUT_SECONDS)
    fb_status, fb_body = _probe_structured_post(
        url,
        headers,
        _structured_probe_payload(profile, "json_object"),
        timeout,
        http_post=http_post,
    )
    fb_ok, fb_reason, fb_detail = _validate_structured_probe_response(fb_status, fb_body, api_key)
    if fb_ok:
        return {
            "ok": True,
            "configured": profile.structured_output,
            "effective": "json_object",
            "fallback": "json_schema->json_object",
            "probed": True,
        }
    return {
        "ok": False,
        "configured": profile.structured_output,
        "reason": fb_reason,
        "statusCode": fb_status,
        "detail": f"after json_schema->json_object fallback: {fb_detail}",
    }


def probe_openai_structured_output(
    profile_name: str,
    profile: CuratorProfileSettings,
    *,
    probe_live: bool = True,
    http_post: _HttpPostFn | None = None,
) -> dict[str, Any]:
    """Verify OpenAI-compatible ``structuredOutput`` capability with HTTP-400 fallback."""
    mode = profile.structured_output
    if mode not in STRUCTURED_OUTPUT_MODES:
        allowed = ", ".join(STRUCTURED_OUTPUT_MODES)
        raise CurationBackendError(
            f"orchestration.curatorPipeline.profiles.{profile_name}.structuredOutput must be "
            f"one of: {allowed}; got {mode!r}"
        )
    if mode == "none" or not probe_live:
        return {"ok": True, "configured": mode, "effective": mode, "probed": False}
    headers: dict[str, str] = {}
    api_key = os.environ.get(profile.api_key_env, "") if profile.api_key_env else ""
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    url = f"{(profile.base_url or '').rstrip('/')}/chat/completions"
    timeout = min(float(profile.timeout_seconds), _PREFLIGHT_TIMEOUT_SECONDS)
    try:
        status, body = _probe_structured_post(
            url, headers, _structured_probe_payload(profile, mode), timeout, http_post=http_post
        )
        if status == 400 and is_context_length_error_body(body):
            return {
                "ok": False,
                "configured": mode,
                "reason": "prompt_budget_exceeded",
                "statusCode": 400,
                "detail": f"HTTP 400: {_redact_and_clip(body, api_key)}",
            }
        if status == 400 and mode == "json_schema" and is_schema_rejection_error_body(body):
            return _probe_structured_fallback(profile, headers, api_key, http_post=http_post)
    except (httpx.HTTPError, OSError, ValueError) as error:
        return {
            "ok": False,
            "configured": mode,
            "reason": "unreachable",
            "detail": _redact_and_clip(str(error), api_key),
        }
    ok, reason, detail = _validate_structured_probe_response(status, body, api_key)
    if ok:
        return {"ok": True, "configured": mode, "effective": mode, "probed": True}
    return {
        "ok": False,
        "configured": mode,
        "reason": reason,
        "statusCode": status,
        "detail": detail,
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
    failure_detail = "Pre-flight check failed."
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
        failure_detail = str(reachability.get("detail") or failure_detail)
    elif profile.kind == "openai_compatible":
        reachability = _probe_openai_endpoint(profile, http_get=http_get)
        checks["endpoint"] = reachability
        ok = bool(reachability.get("ok"))
        failure_detail = str(reachability.get("detail") or failure_detail)
        if ok:
            live_probe = http_get is None and reachability.get("statusCode") is not None
            structured = probe_openai_structured_output(
                resolved_name,
                profile,
                probe_live=live_probe,
            )
            checks["structuredOutput"] = structured
            if not structured.get("ok"):
                ok = False
                failure_detail = str(structured.get("detail") or failure_detail)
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
        **({} if ok else {"detail": failure_detail}),
    }


__all__ = [
    "SUPPORTED_HOST_SEAT_HARNESS",
    "host_seat_exclusion_error",
    "non_claude_host_seat_reason",
    "pinned_paseo_version",
    "probe_openai_structured_output",
    "resolve_profile_name",
    "run_profile_preflight",
    "verify_host_seat_preflight",
]
