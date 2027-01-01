"""Verbatim-preserving JSON path-operation patcher for user settings."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from agents_remember.kernel._agentic_settings_core import EXTRA_ARGS_HARNESSES
from agents_remember.kernel.settings.allowlist import (
    PatchOperation,
    PatchRefusalError,
    dotted_path,
    validate_operation_batch,
)


@dataclass(frozen=True, slots=True)
class PatchResult:
    """Pure result of applying allowlisted path operations to a settings document."""

    document: dict[str, Any]
    changed_paths: tuple[str, ...]
    removed_extra_args_paths: tuple[str, ...]


def apply_settings_operations(
    base_doc: Mapping[str, Any],
    operations: Sequence[PatchOperation],
) -> PatchResult:
    """Apply typed ``set``/``remove`` operations while preserving untouched keys verbatim."""
    validate_operation_batch(operations)
    candidate: dict[str, Any] = copy.deepcopy(dict(base_doc))
    _normalize_touched_investigator_aliases(candidate, operations)
    touched_parents: list[tuple[str, ...]] = []
    removed_extra_args: list[tuple[str, ...]] = []
    changed: list[str] = []

    for operation in operations:
        if _apply_one(candidate, operation, removed_extra_args):
            changed.append(dotted_path(operation.path))
        if operation.op == "remove":
            touched_parents.append(operation.path[:-1])

    _sync_service_tier_keys(candidate, operations, touched_parents)
    _verify_extra_args_removals(candidate, removed_extra_args)
    for parent_path in touched_parents:
        _prune_empty_ancestors(candidate, parent_path)

    return PatchResult(
        document=candidate,
        changed_paths=tuple(dict.fromkeys(changed)),
        removed_extra_args_paths=tuple(dotted_path(p) for p in removed_extra_args),
    )


def _normalize_touched_investigator_aliases(
    candidate: dict[str, Any], operations: Sequence[PatchOperation]
) -> None:
    """Normalize ``system-specialist`` to ``investigator`` only in mappings where edited."""
    orchestration = candidate.get("orchestration")
    if not isinstance(orchestration, dict):
        return
    if any(
        len(op.path) >= 3 and op.path[:3] == ("orchestration", "roles", "investigator")
        for op in operations
    ):
        roles = orchestration.get("roles")
        if isinstance(roles, dict):
            _normalize_alias_in_mapping(roles, owner="orchestration.roles")
    if any(
        len(op.path) >= 4
        and op.path[:4] == ("orchestration", "rolesPerLevel", "portfolio", "investigator")
        for op in operations
    ):
        per_level = orchestration.get("rolesPerLevel")
        if isinstance(per_level, dict):
            portfolio = per_level.get("portfolio")
            if isinstance(portfolio, dict):
                _normalize_alias_in_mapping(
                    portfolio, owner="orchestration.rolesPerLevel.portfolio"
                )


def _normalize_alias_in_mapping(mapping: dict[str, Any], *, owner: str) -> None:
    if "system-specialist" not in mapping:
        return
    alias_val = mapping["system-specialist"]
    if "investigator" in mapping and mapping["investigator"] != alias_val:
        raise PatchRefusalError(
            "conflicting-role-alias",
            f"{owner}.investigator",
            f"{owner}.system-specialist and {owner}.investigator hold different content; "
            "resolve the conflict before editing",
        )
    mapping["investigator"] = mapping.pop("system-specialist")


def _apply_one(
    candidate: dict[str, Any],
    operation: PatchOperation,
    removed_extra_args: list[tuple[str, ...]],
) -> bool:
    path = operation.path
    if len(path) == 3 and path[:2] == ("orchestration", "harnesses"):
        return _apply_harness_operation(candidate, operation)
    if operation.op == "set":
        return _set_path(candidate, path, copy.deepcopy(operation.value))
    if path[-1] == "extraArgs":
        removed_extra_args.append(path)
    return _remove_path(candidate, path)


def _apply_harness_operation(candidate: dict[str, Any], operation: PatchOperation) -> bool:
    harness_id = operation.path[2]
    if operation.op == "set":
        harnesses = _ensure_container(candidate, ("orchestration", "harnesses"))
        existing = harnesses.get(harness_id)
        if isinstance(existing, dict):
            # Preserve any existing inert or extraArgs fields on the harness entry.
            return False
        harnesses[harness_id] = {}
        return True
    harnesses = _traverse_dict(candidate, ("orchestration", "harnesses"))
    if harnesses is None or harness_id not in harnesses:
        return False
    existing = harnesses[harness_id]
    if isinstance(existing, dict) and "extraArgs" in existing:
        raise PatchRefusalError(
            "harness-has-extra-args",
            dotted_path(operation.path),
            f"cannot remove orchestration.harnesses.{harness_id} while it holds extraArgs",
        )
    del harnesses[harness_id]
    return True


def _set_path(root: dict[str, Any], path: tuple[str, ...], value: Any) -> bool:
    parent = _ensure_container(root, path[:-1])
    key = path[-1]
    had_key = key in parent
    prior = parent.get(key)
    parent[key] = value
    return (not had_key) or prior != value


def _remove_path(root: dict[str, Any], path: tuple[str, ...]) -> bool:
    parent = _traverse_dict(root, path[:-1])
    if parent is None or path[-1] not in parent:
        return False
    del parent[path[-1]]
    return True


def _ensure_container(root: dict[str, Any], path: tuple[str, ...]) -> dict[str, Any]:
    cursor = root
    for idx, segment in enumerate(path):
        existing = cursor.get(segment)
        if existing is None:
            if segment in cursor:
                raise PatchRefusalError(
                    "null-container-on-disk",
                    dotted_path(path[: idx + 1]),
                    f"{dotted_path(path[: idx + 1])} is null in the existing file",
                )
            existing = {}
            cursor[segment] = existing
        elif not isinstance(existing, dict):
            raise PatchRefusalError(
                "non-object-container",
                dotted_path(path[: idx + 1]),
                f"{dotted_path(path[: idx + 1])} is not an object",
            )
        cursor = existing
    return cursor


def _traverse_dict(root: dict[str, Any], path: tuple[str, ...]) -> dict[str, Any] | None:
    cursor: Any = root
    for segment in path:
        if not isinstance(cursor, dict) or segment not in cursor:
            return None
        cursor = cursor[segment]
    return cursor if isinstance(cursor, dict) else None


def _sync_service_tier_keys(
    candidate: dict[str, Any],
    operations: Sequence[PatchOperation],
    touched_parents: list[tuple[str, ...]],
) -> None:
    """Keep ``serviceTier`` and ``featureValues.service_tier`` single-key unless both edited."""
    tier_ops: dict[tuple[str, ...], set[str]] = {}
    for operation in operations:
        prefix, kind = _service_tier_target(operation)
        if prefix is not None and kind is not None:
            tier_ops.setdefault(prefix, set()).add(kind)

    for prefix, kinds in tier_ops.items():
        if len(kinds) > 1:
            # Caller explicitly touched both in one request: preserve for conflict validation.
            continue
        _apply_tier_sync_for_row(candidate, prefix, next(iter(kinds)), touched_parents)


def _apply_tier_sync_for_row(
    candidate: dict[str, Any],
    prefix: tuple[str, ...],
    kind: str,
    touched_parents: list[tuple[str, ...]],
) -> None:
    row = _traverse_dict(candidate, prefix)
    if row is None:
        return
    if kind == "serviceTier":
        features = row.get("featureValues")
        if isinstance(features, dict) and "service_tier" in features:
            del features["service_tier"]
            touched_parents.append((*prefix, "featureValues"))
    elif "serviceTier" in row:
        del row["serviceTier"]
        touched_parents.append(prefix)


def _service_tier_target(operation: PatchOperation) -> tuple[tuple[str, ...] | None, str | None]:
    path = operation.path
    if len(path) >= 2 and path[-1] == "serviceTier":
        return path[:-1], "serviceTier"
    if len(path) >= 3 and path[-2:] == ("featureValues", "service_tier"):
        return path[:-2], "feature_service_tier"
    if (
        len(path) >= 2
        and path[-1] == "featureValues"
        and operation.op == "set"
        and isinstance(operation.value, dict)
        and "service_tier" in operation.value
    ):
        return path[:-1], "feature_service_tier"
    return None, None


def _verify_extra_args_removals(
    candidate: dict[str, Any], removed_paths: Sequence[tuple[str, ...]]
) -> None:
    """Admit ``extraArgs`` removal only when the role's effective harness is off ``claude``."""
    orchestration = candidate.get("orchestration")
    spawn_harness = _spawn_harness(orchestration)
    for path in removed_paths:
        effective = _effective_row_harness(orchestration, path[:-1], spawn_harness)
        if effective is None or effective in EXTRA_ARGS_HARNESSES:
            raise PatchRefusalError(
                "extra-args-remove-requires-off-claude",
                dotted_path(path),
                f"removing {dotted_path(path)} is admitted only when switching that role to a "
                f"harness outside {', '.join(sorted(EXTRA_ARGS_HARNESSES))}",
            )


def _spawn_harness(orchestration: Any) -> str | None:
    if not isinstance(orchestration, dict):
        return None
    spawn = orchestration.get("spawn")
    if not isinstance(spawn, dict):
        return None
    harness = spawn.get("harness")
    return harness if isinstance(harness, str) and harness.strip() else None


def _effective_row_harness(
    orchestration: Any, row_path: tuple[str, ...], spawn_harness: str | None
) -> str | None:
    if not isinstance(orchestration, dict):
        return spawn_harness
    row = _traverse_dict({"orchestration": orchestration}, row_path)
    if isinstance(row, dict):
        direct = row.get("harness")
        if isinstance(direct, str) and direct.strip():
            return direct
    if len(row_path) == 4 and row_path[:2] == ("orchestration", "rolesPerLevel"):
        role = row_path[3]
        roles = orchestration.get("roles")
        if isinstance(roles, dict):
            flat_row = roles.get(role)
            if isinstance(flat_row, dict):
                flat_harness = flat_row.get("harness")
                if isinstance(flat_harness, str) and flat_harness.strip():
                    return flat_harness
    return spawn_harness


def _prune_empty_ancestors(candidate: dict[str, Any], start_path: tuple[str, ...]) -> None:
    """Remove empty dicts upward from ``start_path`` without writing ``null`` anywhere."""
    current = start_path
    while current:
        # Preserve explicitly registered custom harness empty dicts (orchestration.harnesses.<id>).
        if len(current) == 3 and current[:2] == ("orchestration", "harnesses"):
            current = current[:-1]
            continue
        node = _traverse_dict(candidate, current)
        if node is None or node:
            break
        parent = _traverse_dict(candidate, current[:-1])
        if parent is None:
            break
        del parent[current[-1]]
        current = current[:-1]
