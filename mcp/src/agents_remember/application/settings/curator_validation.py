"""Candidate Curator pipeline profile validation (prompt budget & host_seat exclusion)."""

from __future__ import annotations

from agents_remember.application.curation_pipeline.backends import preflight
from agents_remember.application.curation_pipeline.backends.token_gate import compute_prompt_budget
from agents_remember.errors import CurationBackendError, HostPortUnbound
from agents_remember.kernel._agentic_settings_core import (
    AgenticSettings,
    CuratorProfileSettings,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.settings.responses import SettingsIssueDTO


def validate_candidate_curator_profiles(
    config: McpRuntimeConfig,
    settings: AgenticSettings | None,
) -> tuple[SettingsIssueDTO, ...]:
    """Validate candidate ``curatorPipeline`` profiles in memory (never re-reading disk)."""
    if settings is None:
        return ()
    issues: list[SettingsIssueDTO] = []
    for name, profile in sorted(settings.curator_pipeline.profiles.items()):
        _check_one_curator_profile(config, name, profile, issues)
    return tuple(issues)


def _check_one_curator_profile(
    config: McpRuntimeConfig,
    name: str,
    profile: CuratorProfileSettings,
    issues: list[SettingsIssueDTO],
) -> None:
    prefix = f"orchestration.curatorPipeline.profiles.{name}"
    if profile.kind == "host_seat":
        err = _host_seat_error(config, name, profile)
        if err is not None:
            issues.append(
                SettingsIssueDTO(
                    path=f"{prefix}.harness",
                    code="host-seat-exclusion-refused",
                    message=err,
                    severity="error",
                )
            )
    if profile.max_context is None:
        issues.append(
            SettingsIssueDTO(
                path=f"{prefix}.maxContext",
                code="curator-profile-prompt-budget",
                message=f"profile {name!r} is missing maxContext",
                severity="error",
            )
        )
        return
    overhead = profile.harness_overhead_tokens if profile.kind == "host_seat" else 0
    try:
        compute_prompt_budget(
            profile.max_context, profile.effective_max_tokens, overhead_tokens=overhead
        )
    except (CurationBackendError, ValueError) as error:
        issues.append(
            SettingsIssueDTO(
                path=f"{prefix}.maxContext",
                code="curator-profile-prompt-budget",
                message=str(error),
                severity="error",
            )
        )


def _host_seat_error(
    config: McpRuntimeConfig, name: str, profile: CuratorProfileSettings
) -> str | None:
    try:
        return preflight.host_seat_exclusion_error(name, profile, config)
    except HostPortUnbound:
        if (profile.harness or "") != preflight.SUPPORTED_HOST_SEAT_HARNESS:
            return preflight.unsupported_host_seat_reason(name, profile.harness or "")
        return None
