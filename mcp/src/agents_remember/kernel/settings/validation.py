"""Pure candidate validation and launch-time invariant checks for user settings."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from agents_remember.errors import CurationBackendError
from agents_remember.kernel._agentic_settings_core import (
    CAPABILITY_IDS,
    CURATOR_PIPELINE_HARNESS,
    EXTRA_ARGS_HARNESSES,
    AgenticSettings,
    AgenticSettingsError,
    RoleKnobs,
)
from agents_remember.kernel.agentic_settings import validate_agentic_settings_layers
from agents_remember.kernel.settings.projection import render_settings_diff
from agents_remember.kernel.settings.prompt_budget import compute_curator_prompt_budget


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """One structured validation finding bound to a dotted settings path."""

    path: str
    code: str
    message: str
    severity: Literal["error", "warning"] = "error"


@dataclass(frozen=True, slots=True)
class DeferredExtraArgsConflict:
    """Structured conflict when a role holds hidden ``extraArgs`` on a non-Claude harness."""

    path: str
    role: str
    level: str | None
    target_harness: str
    flag_names: tuple[str, ...]
    code: Literal["deferred-extra-args-incompatible"] = "deferred-extra-args-incompatible"
    message: str = ""


@dataclass(frozen=True, slots=True)
class RepoLayerInput:
    """Optional repository settings layer merged over the candidate user document."""

    document: Mapping[str, Any] | None
    source: Path | None


@dataclass(frozen=True, slots=True)
class KernelValidationResult:
    """Pure validation outcome for one candidate user settings document."""

    settings: AgenticSettings | None
    field_errors: tuple[ValidationIssue, ...]
    deferred_extra_args_conflicts: tuple[DeferredExtraArgsConflict, ...]
    diff_text: str


def has_empty_instruction_overwrite(text: str | None) -> bool:
    """Return True when ``text`` starts with ``<overwrite>`` followed by no instructions."""
    if not isinstance(text, str) or not text.strip():
        return False
    lines = text.splitlines(keepends=True)
    first = next((idx for idx, line in enumerate(lines) if line.strip()), None)
    if first is None or lines[first].strip() != "<overwrite>":
        return False
    delivered = "".join(lines[:first] + lines[first + 1 :])
    return not delivered.strip()


def detect_deferred_extra_args_conflicts(
    candidate_doc: Mapping[str, Any],
) -> tuple[DeferredExtraArgsConflict, ...]:
    """Detect role rows holding ``extraArgs`` while targeting a harness outside Claude."""
    orchestration = candidate_doc.get("orchestration")
    if not isinstance(orchestration, dict):
        return ()
    spawn_harness = _spawn_harness(orchestration)
    conflicts: list[DeferredExtraArgsConflict] = []
    roles = orchestration.get("roles")
    if isinstance(roles, dict):
        for role, row in sorted(roles.items()):
            conflict = _row_extra_args_conflict(
                role=role,
                level=None,
                row=row,
                flat_harness=None,
                spawn_harness=spawn_harness,
            )
            if conflict is not None:
                conflicts.append(conflict)
    per_level = orchestration.get("rolesPerLevel")
    if isinstance(per_level, dict):
        for level, level_roles in sorted(per_level.items()):
            if not isinstance(level_roles, dict):
                continue
            for role, row in sorted(level_roles.items()):
                flat_harness = _flat_role_harness(roles, role)
                conflict = _row_extra_args_conflict(
                    role=role,
                    level=level,
                    row=row,
                    flat_harness=flat_harness,
                    spawn_harness=spawn_harness,
                )
                if conflict is not None:
                    conflicts.append(conflict)
    return tuple(conflicts)


def check_curator_profile_references(
    base_doc: Mapping[str, Any], candidate_doc: Mapping[str, Any]
) -> tuple[ValidationIssue, ...]:
    """Refuse removing or renaming a Curator profile still referenced in the candidate."""
    removed = sorted(_profile_names(base_doc) - _profile_names(candidate_doc))
    if not removed:
        return ()
    removed_set = set(removed)
    issues: list[ValidationIssue] = []
    orchestration = candidate_doc.get("orchestration")
    if not isinstance(orchestration, dict):
        return ()
    pipeline = orchestration.get("curatorPipeline")
    if isinstance(pipeline, dict):
        default_profile = pipeline.get("defaultProfile")
        if isinstance(default_profile, str) and default_profile in removed_set:
            issues.append(
                ValidationIssue(
                    path="orchestration.curatorPipeline.defaultProfile",
                    code="curator-profile-in-use",
                    message=(
                        f"profile {default_profile!r} cannot be deleted or renamed while "
                        "referenced by orchestration.curatorPipeline.defaultProfile"
                    ),
                )
            )
    _check_curator_role_profile_refs(orchestration, removed_set, issues)
    return tuple(issues)


def validate_candidate_document(
    base_doc: Mapping[str, Any],
    candidate_doc: Mapping[str, Any],
    user_source: Path,
    *,
    repo_layer: RepoLayerInput | None = None,
    file_exists: bool = True,
) -> KernelValidationResult:
    """Run full-strict-merge kernel validation and pure launch-time checks on ``candidate_doc``."""
    diff_text = render_settings_diff(base_doc, candidate_doc, file_exists=file_exists)
    deferred_conflicts = detect_deferred_extra_args_conflicts(candidate_doc)
    errors: list[ValidationIssue] = [
        ValidationIssue(path=conflict.path, code=conflict.code, message=conflict.message)
        for conflict in deferred_conflicts
    ]
    errors.extend(check_curator_profile_references(base_doc, candidate_doc))
    errors.extend(_check_capability_step_up(candidate_doc))

    parsed: AgenticSettings | None = None
    repo_doc = repo_layer.document if repo_layer is not None else None
    repo_source = repo_layer.source if repo_layer is not None else None
    try:
        parsed = validate_agentic_settings_layers(
            dict(candidate_doc),
            user_source,
            repo_data=dict(repo_doc) if repo_doc is not None else None,
            repo_source=repo_source,
            emit_alias_warnings=False,
        )
    except AgenticSettingsError as error:
        if not _is_already_reported_extra_args_error(str(error), deferred_conflicts):
            errors.append(
                ValidationIssue(
                    path=_extract_error_path(str(error)),
                    code="settings-schema-invalid",
                    message=str(error),
                )
            )

    if parsed is not None:
        errors.extend(_check_launch_invariants(parsed))

    return KernelValidationResult(
        settings=parsed,
        field_errors=tuple(errors),
        deferred_extra_args_conflicts=deferred_conflicts,
        diff_text=diff_text,
    )


def _spawn_harness(orchestration: Mapping[str, Any]) -> str | None:
    spawn = orchestration.get("spawn")
    if not isinstance(spawn, dict):
        return None
    harness = spawn.get("harness")
    return harness if isinstance(harness, str) and harness.strip() else None


def _flat_role_harness(roles: Any, role: str) -> str | None:
    if not isinstance(roles, dict):
        return None
    row = roles.get(role)
    if row is None and role == "investigator":
        row = roles.get("system-specialist")
    if not isinstance(row, dict):
        return None
    harness = row.get("harness")
    return harness if isinstance(harness, str) and harness.strip() else None


def _row_extra_args_conflict(
    *,
    role: str,
    level: str | None,
    row: Any,
    flat_harness: str | None,
    spawn_harness: str | None,
) -> DeferredExtraArgsConflict | None:
    if not isinstance(row, dict) or not isinstance(row.get("extraArgs"), dict):
        return None
    direct_harness = row.get("harness")
    target = (
        direct_harness
        if isinstance(direct_harness, str) and direct_harness.strip()
        else (flat_harness or spawn_harness)
    )
    if target is None or target in EXTRA_ARGS_HARNESSES:
        return None
    canonical_role = "investigator" if role == "system-specialist" else role
    prefix = (
        f"orchestration.rolesPerLevel.{level}.{canonical_role}"
        if level is not None
        else f"orchestration.roles.{canonical_role}"
    )
    flags = tuple(sorted(str(k) for k in row["extraArgs"]))
    return DeferredExtraArgsConflict(
        path=f"{prefix}.extraArgs",
        role=canonical_role,
        level=level,
        target_harness=target,
        flag_names=flags,
        message=(
            f"Role {canonical_role!r} holds Claude extraArgs ({', '.join(flags) or 'empty'}) "
            f"incompatible with {target!r}; remove {prefix}.extraArgs to switch harness"
        ),
    )


def _profile_names(doc: Mapping[str, Any]) -> set[str]:
    orchestration = doc.get("orchestration")
    pipeline = orchestration.get("curatorPipeline") if isinstance(orchestration, dict) else None
    profiles = pipeline.get("profiles") if isinstance(pipeline, dict) else None
    return {str(name) for name in profiles} if isinstance(profiles, dict) else set()


def _check_curator_role_profile_refs(
    orchestration: Mapping[str, Any],
    removed: set[str],
    issues: list[ValidationIssue],
) -> None:
    roles = orchestration.get("roles")
    flat_curator = roles.get("curator") if isinstance(roles, dict) else None
    flat_is_pipeline = (
        isinstance(flat_curator, dict) and flat_curator.get("harness") == CURATOR_PIPELINE_HARNESS
    )
    if flat_is_pipeline and isinstance(flat_curator, dict):
        _append_removed_profile_issue(
            flat_curator.get("model"),
            "orchestration.roles.curator.model",
            removed,
            issues,
        )
    per_level = orchestration.get("rolesPerLevel")
    if not isinstance(per_level, dict):
        return
    for level, level_roles in sorted(per_level.items()):
        level_curator = level_roles.get("curator") if isinstance(level_roles, dict) else None
        if not isinstance(level_curator, dict):
            continue
        harness = level_curator.get("harness")
        effective_pipeline = (
            harness == CURATOR_PIPELINE_HARNESS if harness is not None else flat_is_pipeline
        )
        if effective_pipeline:
            _append_removed_profile_issue(
                level_curator.get("model"),
                f"orchestration.rolesPerLevel.{level}.curator.model",
                removed,
                issues,
            )


def _append_removed_profile_issue(
    model: Any, path: str, removed: set[str], issues: list[ValidationIssue]
) -> None:
    if isinstance(model, str) and model in removed:
        issues.append(
            ValidationIssue(
                path=path,
                code="curator-profile-in-use",
                message=f"profile {model!r} cannot be deleted or renamed while referenced by {path}",
            )
        )


def _check_capability_step_up(candidate_doc: Mapping[str, Any]) -> list[ValidationIssue]:
    orchestration = candidate_doc.get("orchestration")
    roles = orchestration.get("roles") if isinstance(orchestration, dict) else None
    if not isinstance(roles, dict):
        return []
    return [
        ValidationIssue(
            path=f"orchestration.roles.{cap}.stepUp",
            code="step-up-forbidden-on-capability",
            message=f"stepUp is not supported on {cap!r}",
        )
        for cap in sorted(CAPABILITY_IDS)
        if isinstance(roles.get(cap), dict) and "stepUp" in roles[cap]
    ]


def _check_launch_invariants(settings: AgenticSettings) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    for role, knobs in sorted(settings.roles.items()):
        _check_knobs_launch_invariants(knobs, f"orchestration.roles.{role}", issues)
    for level, roles in sorted(settings.roles_per_level.items()):
        for role, knobs in sorted(roles.items()):
            _check_knobs_launch_invariants(
                knobs, f"orchestration.rolesPerLevel.{level}.{role}", issues
            )
    _check_candidate_curator_pipeline(settings, issues)
    return issues


def _check_knobs_launch_invariants(
    knobs: RoleKnobs, prefix: str, issues: list[ValidationIssue]
) -> None:
    if has_empty_instruction_overwrite(knobs.notes):
        issues.append(
            ValidationIssue(
                path=f"{prefix}.notes",
                code="empty_instruction_overwrite",
                message=f"{prefix}.notes contains <overwrite> without instructions",
            )
        )
    if (
        knobs.service_tier
        and "service_tier" in knobs.feature_values
        and str(knobs.feature_values["service_tier"]).casefold() != knobs.service_tier.casefold()
    ):
        issues.append(
            ValidationIssue(
                path=f"{prefix}.serviceTier",
                code="conflicting_service_tier",
                message=(
                    f"{prefix}.serviceTier ({knobs.service_tier!r}) and "
                    f"{prefix}.featureValues.service_tier ({knobs.feature_values['service_tier']!r}) "
                    "name different service tiers"
                ),
            )
        )
    if knobs.step_up is not None:
        _check_knobs_launch_invariants(knobs.step_up.choices, f"{prefix}.stepUp", issues)


def _check_candidate_curator_pipeline(
    settings: AgenticSettings, issues: list[ValidationIssue]
) -> None:
    pipeline = settings.curator_pipeline
    for name, profile in sorted(pipeline.profiles.items()):
        if profile.max_context is None:
            issues.append(
                ValidationIssue(
                    path=f"orchestration.curatorPipeline.profiles.{name}.maxContext",
                    code="curator-profile-prompt-budget",
                    message=f"profile {name!r} is missing maxContext",
                )
            )
            continue
        overhead = profile.harness_overhead_tokens if profile.kind == "host_seat" else 0
        try:
            compute_curator_prompt_budget(
                profile.max_context, profile.effective_max_tokens, overhead_tokens=overhead
            )
        except CurationBackendError as error:
            issues.append(
                ValidationIssue(
                    path=f"orchestration.curatorPipeline.profiles.{name}.maxContext",
                    code="curator-profile-prompt-budget",
                    message=str(error),
                )
            )

    _check_curator_slot_profile_exists(
        settings.roles.get("curator"),
        pipeline,
        owner="orchestration.roles.curator",
        issues=issues,
    )
    for level, roles in sorted(settings.roles_per_level.items()):
        if "curator" not in roles:
            continue
        resolved = settings.resolved_role_knobs("curator", level)
        _check_curator_slot_profile_exists(
            resolved,
            pipeline,
            owner=f"orchestration.rolesPerLevel.{level}.curator",
            issues=issues,
        )


def _check_curator_slot_profile_exists(
    knobs: RoleKnobs | None,
    pipeline: Any,
    *,
    owner: str,
    issues: list[ValidationIssue],
) -> None:
    if knobs is None or knobs.harness != CURATOR_PIPELINE_HARNESS:
        return
    chosen = knobs.model if knobs.model is not None else pipeline.default_profile
    if chosen is None:
        issues.append(
            ValidationIssue(
                path=f"{owner}.model",
                code="curator-pipeline-profile-missing",
                message=(
                    f"{owner} selects {CURATOR_PIPELINE_HARNESS!r} with no model and no "
                    "orchestration.curatorPipeline.defaultProfile"
                ),
            )
        )
        return
    if chosen not in pipeline.profiles:
        issues.append(
            ValidationIssue(
                path=f"{owner}.model",
                code="curator-pipeline-profile-not-found",
                message=(
                    f"{owner} references profile {chosen!r}, which does not exist in "
                    "orchestration.curatorPipeline.profiles (exact case-sensitive match required)"
                ),
            )
        )


def _is_already_reported_extra_args_error(
    message: str, conflicts: tuple[DeferredExtraArgsConflict, ...]
) -> bool:
    return any(conflict.path in message for conflict in conflicts)


def _extract_error_path(message: str) -> str:
    for token in message.split():
        cleaned = token.strip(":,;()[]'\"")
        if cleaned.startswith("orchestration."):
            return cleaned
    return "orchestration"
