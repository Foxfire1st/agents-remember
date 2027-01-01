"""Allowlisted path-operation vocabulary and pure structural admission checks."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from agents_remember.kernel._agentic_settings_core import (
    CAPABILITY_IDS,
    CURATOR_PIPELINE_HARNESS,
    KNOWN_CURATOR_PROFILE_FIELDS,
    KNOWN_ROLES,
    SEAT_VARIANT_ROWS,
    STEP_UP_COUNTED_ROLES,
    AgenticSettingsError,
)

EDITABLE_ROLES: frozenset[str] = KNOWN_ROLES | CAPABILITY_IDS | SEAT_VARIANT_ROWS

EFFECTIVE_ROLE_LEVELS: dict[str, str | None] = {
    "architect": "portfolio",
    "investigator": "portfolio",
    "orchestrator": "portfolio",
    "manager": "master",
    "worker": "leaf",
    "consolidator": "leaf",
    "reviewer": "leaf",
    "curator": "leaf",
    "consolidation-reviewer": "leaf",
    "bootstrap": None,
    "review-presenter": None,
}

ROLE_EDITABLE_FIELDS: frozenset[str] = frozenset(
    {
        "harness",
        "model",
        "effort",
        "mode",
        "serviceTier",
        "featureValues",
        "notes",
        "stepUp",
    }
)

STEP_UP_EDITABLE_FIELDS: frozenset[str] = frozenset(
    {
        "harness",
        "model",
        "effort",
        "mode",
        "serviceTier",
        "featureValues",
        "notes",
        "afterTries",
    }
)

CURATOR_PROFILE_EDITABLE_FIELDS: frozenset[str] = (
    KNOWN_CURATOR_PROFILE_FIELDS["host_seat"] | KNOWN_CURATOR_PROFILE_FIELDS["openai_compatible"]
)

WORKFLOW_ALLOWED_PATHS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("orchestration", "spawn", "harness"),
        ("orchestration", "loops", "defaults", "maxRounds"),
        ("orchestration", "roleMessageLimit"),
        ("orchestration", "landing", "commitCheckTimeoutSeconds"),
        ("orchestration", "qualityGate", "masterFullCheck"),
        ("orchestration", "qualityGate", "memoryCapBytes"),
    }
)

_STEP_UP_FORBIDDEN_ROLES: frozenset[str] = CAPABILITY_IDS


class PatchRefusalError(AgenticSettingsError):
    """Raised when a typed path operation violates the editable settings allowlist."""

    def __init__(self, code: str, path: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.path = path
        self.detail = detail


@dataclass(frozen=True, slots=True)
class PatchOperation:
    """One typed ``set`` or ``remove`` operation addressed by exact JSON path segments."""

    op: Literal["set", "remove"]
    path: tuple[str, ...]
    value: Any = None


def dotted_path(path: Sequence[str]) -> str:
    """Render path segments as a dotted JSON key path for diagnostics."""
    return ".".join(path)


def validate_operation_batch(operations: Sequence[PatchOperation]) -> None:
    """Validate every operation in ``operations`` and refuse duplicate or overlapping paths."""
    seen: list[tuple[str, ...]] = []
    for operation in operations:
        validate_operation(operation)
        for prior in seen:
            if operation.path == prior:
                dot = dotted_path(operation.path)
                raise PatchRefusalError(
                    "duplicate-operation-path",
                    dot,
                    f"duplicate operation targeting {dot}; each path may appear at most once",
                )
            if _is_prefix(prior, operation.path) or _is_prefix(operation.path, prior):
                dot = dotted_path(operation.path)
                prior_dot = dotted_path(prior)
                raise PatchRefusalError(
                    "overlapping-operation-path",
                    dot,
                    f"overlapping operations target {prior_dot} and {dot}",
                )
        seen.append(operation.path)


def validate_operation(operation: PatchOperation) -> None:
    """Validate one path operation against the v1 editable settings allowlist."""
    if operation.op not in ("set", "remove"):
        raise PatchRefusalError(
            "invalid-operation-kind",
            dotted_path(operation.path),
            f"unsupported operation {operation.op!r}; expected 'set' or 'remove'",
        )
    if not operation.path or any(
        not isinstance(segment, str) or not segment.strip() for segment in operation.path
    ):
        raise PatchRefusalError(
            "invalid-operation-path",
            dotted_path(operation.path),
            "operation path must be a non-empty list of non-empty key strings",
        )
    if operation.op == "set" and operation.value is None:
        dot = dotted_path(operation.path)
        raise PatchRefusalError(
            "null-value-forbidden",
            dot,
            f"setting {dot} to null is refused; use op='remove' to clear a setting",
        )
    if operation.op == "remove" and operation.value is not None:
        dot = dotted_path(operation.path)
        raise PatchRefusalError(
            "remove-value-forbidden",
            dot,
            f"remove operation for {dot} must not supply a value",
        )
    _dispatch_path_validation(operation)


def _dispatch_path_validation(operation: PatchOperation) -> None:
    path = operation.path
    if path in WORKFLOW_ALLOWED_PATHS:
        return
    if len(path) < 2 or path[0] != "orchestration":
        _refuse_path(path, "only allowlisted orchestration.* paths may be edited")
    family = path[1]
    if family == "roles":
        _validate_role_path(operation, role_index=2, level=None)
        return
    if family == "rolesPerLevel":
        _validate_roles_per_level_path(operation)
        return
    if family == "harnesses":
        _validate_harness_path(operation)
        return
    if family == "curatorPipeline":
        _validate_curator_pipeline_path(operation)
        return
    _refuse_path(path, f"{dotted_path(path)} is not an allowlisted editable path")


def _validate_roles_per_level_path(operation: PatchOperation) -> None:
    path = operation.path
    if len(path) < 5:
        _refuse_path(path, f"{dotted_path(path)} must address a role field under rolesPerLevel")
    level = path[2]
    role = path[3]
    if role not in EDITABLE_ROLES:
        _refuse_path(path, f"role {role!r} is not editable")
    expected_level = EFFECTIVE_ROLE_LEVELS.get(role)
    if expected_level is None:
        _refuse_path(
            path,
            f"role {role!r} has no per-level override surface; edit orchestration.roles.{role}",
        )
    if level != expected_level:
        _refuse_path(
            path,
            f"role {role!r} belongs to level {expected_level!r}, not {level!r}",
        )
    _validate_role_path(operation, role_index=3, level=level)


def _validate_role_path(operation: PatchOperation, *, role_index: int, level: str | None) -> None:
    path = operation.path
    if len(path) <= role_index + 1:
        _refuse_path(path, f"{dotted_path(path)} must address an editable field of the role")
    role = path[role_index]
    if role not in EDITABLE_ROLES:
        _refuse_path(path, f"role {role!r} is not editable")
    field = path[role_index + 1]
    tail = path[role_index + 2 :]
    if field == "extraArgs":
        _validate_extra_args_escape_hatch(operation, role=role, tail=tail)
        return
    if field not in ROLE_EDITABLE_FIELDS:
        _refuse_path(path, f"field {field!r} on role {role!r} is not editable")
    if field == "stepUp":
        _validate_step_up_path(operation, role=role, tail=tail)
        return
    if field == "featureValues":
        _validate_feature_values_path(operation, tail=tail)
        return
    if tail:
        _refuse_path(path, f"{dotted_path(path)} addresses below scalar field {field!r}")
    if field == "harness" and operation.op == "set":
        _validate_role_harness_value(operation, role=role, in_step_up=False)
    _ = level


def _validate_extra_args_escape_hatch(
    operation: PatchOperation, *, role: str, tail: tuple[str, ...]
) -> None:
    path = operation.path
    if role in CAPABILITY_IDS:
        _refuse_path(path, f"capability {role!r} never holds extraArgs")
    if tail or operation.op != "remove":
        raise PatchRefusalError(
            "extra-args-edit-refused",
            dotted_path(path),
            "extraArgs editing is not supported; only whole-key removal is admitted when "
            "switching a role away from a supported extraArgs harness",
        )


def _validate_step_up_path(operation: PatchOperation, *, role: str, tail: tuple[str, ...]) -> None:
    path = operation.path
    if role in _STEP_UP_FORBIDDEN_ROLES:
        raise PatchRefusalError(
            "step-up-forbidden-on-capability",
            dotted_path(path),
            f"stepUp is not supported on {role!r}",
        )
    if not tail:
        if operation.op == "set":
            _validate_step_up_object(operation.value, role=role, path=path)
        return
    step_field = tail[0]
    step_tail = tail[1:]
    if step_field == "extraArgs":
        raise PatchRefusalError(
            "step-up-extra-args-forbidden",
            dotted_path(path),
            "stepUp cannot carry extraArgs",
        )
    if step_field not in STEP_UP_EDITABLE_FIELDS:
        _refuse_path(path, f"stepUp field {step_field!r} is not editable")
    if step_field == "afterTries" and role not in STEP_UP_COUNTED_ROLES:
        raise PatchRefusalError(
            "after-tries-not-counted-role",
            dotted_path(path),
            f"stepUp.afterTries is only allowed for {', '.join(sorted(STEP_UP_COUNTED_ROLES))}",
        )
    if step_field == "featureValues":
        _validate_feature_values_path(operation, tail=step_tail)
        return
    if step_tail:
        _refuse_path(path, f"{dotted_path(path)} addresses below scalar stepUp.{step_field}")
    if step_field == "harness" and operation.op == "set":
        _validate_role_harness_value(operation, role=role, in_step_up=True)


def _validate_step_up_object(value: Any, *, role: str, path: tuple[str, ...]) -> None:
    dot = dotted_path(path)
    if not isinstance(value, dict):
        raise PatchRefusalError("invalid-step-up", dot, f"{dot} must be an object")
    if "extraArgs" in value:
        raise PatchRefusalError(
            "step-up-extra-args-forbidden",
            f"{dot}.extraArgs",
            "stepUp cannot carry extraArgs",
        )
    unknown = sorted(set(value) - STEP_UP_EDITABLE_FIELDS)
    if unknown:
        raise PatchRefusalError(
            "unknown-step-up-field",
            dot,
            f"unsupported stepUp field(s): {', '.join(unknown)}",
        )
    if "afterTries" in value and role not in STEP_UP_COUNTED_ROLES:
        raise PatchRefusalError(
            "after-tries-not-counted-role",
            f"{dot}.afterTries",
            f"stepUp.afterTries is only allowed for {', '.join(sorted(STEP_UP_COUNTED_ROLES))}",
        )
    if value.get("harness") == CURATOR_PIPELINE_HARNESS:
        raise PatchRefusalError(
            "curator-pipeline-forbidden",
            f"{dot}.harness",
            f"{CURATOR_PIPELINE_HARNESS!r} is forbidden inside stepUp",
        )


def _validate_feature_values_path(operation: PatchOperation, *, tail: tuple[str, ...]) -> None:
    path = operation.path
    if len(tail) > 1:
        _refuse_path(path, f"{dotted_path(path)} addresses below a featureValues entry")
    if not tail and operation.op == "set" and not isinstance(operation.value, dict):
        raise PatchRefusalError(
            "invalid-feature-values",
            dotted_path(path),
            f"{dotted_path(path)} must be an object",
        )


def _validate_role_harness_value(operation: PatchOperation, *, role: str, in_step_up: bool) -> None:
    value = operation.value
    if value != CURATOR_PIPELINE_HARNESS:
        return
    if in_step_up or role != "curator":
        raise PatchRefusalError(
            "curator-pipeline-forbidden",
            dotted_path(operation.path),
            f"{CURATOR_PIPELINE_HARNESS!r} is admitted only on curator role harness (not "
            "non-curator roles or stepUp)",
        )


def _validate_harness_path(operation: PatchOperation) -> None:
    path = operation.path
    if len(path) != 3:
        _refuse_path(path, "harnesses edits must target orchestration.harnesses.<id>")
    harness_id = path[2]
    if harness_id == CURATOR_PIPELINE_HARNESS:
        raise PatchRefusalError(
            "curator-pipeline-forbidden",
            dotted_path(path),
            f"{CURATOR_PIPELINE_HARNESS!r} cannot be registered in orchestration.harnesses",
        )
    if operation.op == "set" and (not isinstance(operation.value, dict) or operation.value != {}):
        raise PatchRefusalError(
            "harness-entry-must-be-empty-object",
            dotted_path(path),
            "custom harness registration must supply an empty object {}",
        )


def _validate_curator_pipeline_path(operation: PatchOperation) -> None:
    path = operation.path
    if len(path) < 3:
        _refuse_path(path, "curatorPipeline edits must target defaultProfile or profiles")
    sub = path[2]
    if sub == "defaultProfile":
        if len(path) != 3:
            _refuse_path(path, "defaultProfile is a scalar string")
        return
    if sub != "profiles":
        _refuse_path(path, f"unknown curatorPipeline key {sub!r}")
    if len(path) == 3:
        if operation.op == "set" and not isinstance(operation.value, dict):
            raise PatchRefusalError(
                "invalid-curator-profiles",
                dotted_path(path),
                "orchestration.curatorPipeline.profiles must be an object",
            )
        return
    if len(path) == 4:
        if operation.op == "set" and not isinstance(operation.value, dict):
            raise PatchRefusalError(
                "invalid-curator-profile",
                dotted_path(path),
                f"{dotted_path(path)} must be an object",
            )
        return
    if len(path) == 5 and path[4] in CURATOR_PROFILE_EDITABLE_FIELDS:
        return
    _refuse_path(path, f"{dotted_path(path)} is not an allowlisted curatorPipeline path")


def _is_prefix(prefix: tuple[str, ...], full: tuple[str, ...]) -> bool:
    return len(prefix) < len(full) and full[: len(prefix)] == prefix


def _refuse_path(path: Sequence[str], detail: str) -> None:
    raise PatchRefusalError("path-not-allowlisted", dotted_path(path), detail)
