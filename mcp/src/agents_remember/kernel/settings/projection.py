"""Read-only editable projections, preserved-key extraction, and unified JSON diff."""

from __future__ import annotations

import copy
import difflib
import json
from collections.abc import Mapping
from typing import Any

from agents_remember.kernel._agentic_settings_core import CAPABILITY_IDS
from agents_remember.kernel.settings.allowlist import (
    EDITABLE_ROLES,
    EFFECTIVE_ROLE_LEVELS,
    ROLE_EDITABLE_FIELDS,
    STEP_UP_EDITABLE_FIELDS,
)


def render_settings_diff(
    base_doc: Mapping[str, Any],
    candidate_doc: Mapping[str, Any],
    *,
    file_exists: bool = True,
) -> str:
    """Render a deterministic unified diff between formatted user settings documents."""
    before_text = json.dumps(base_doc, indent=2, ensure_ascii=False) + "\n" if file_exists else ""
    after_text = json.dumps(candidate_doc, indent=2, ensure_ascii=False) + "\n"
    if before_text == after_text:
        return ""
    diff_lines = difflib.unified_diff(
        before_text.splitlines(keepends=True),
        after_text.splitlines(keepends=True),
        fromfile="settings.json (current)",
        tofile="settings.json (candidate)",
    )
    return "".join(diff_lines)


def project_editable_settings(raw_doc: Mapping[str, Any]) -> dict[str, Any]:
    """Project only v1-editable user settings fields from raw parsed user JSON."""
    orchestration = raw_doc.get("orchestration")
    if not isinstance(orchestration, dict):
        return _empty_editable_projection()
    roles_projected = _project_roles_map(orchestration.get("roles"), allow_all_roles=True)
    per_level_projected: dict[str, dict[str, Any]] = {}
    raw_levels = orchestration.get("rolesPerLevel")
    if isinstance(raw_levels, dict):
        for level in ("leaf", "master", "portfolio"):
            level_raw = raw_levels.get(level)
            if isinstance(level_raw, dict):
                projected = _project_roles_map(level_raw, level_filter=level)
                if projected:
                    per_level_projected[level] = projected
    return {
        "roles": roles_projected,
        "rolesPerLevel": per_level_projected,
        "spawn": _project_spawn(orchestration.get("spawn")),
        "harnesses": _project_harnesses(orchestration.get("harnesses")),
        "curatorPipeline": _project_curator_pipeline(orchestration.get("curatorPipeline")),
        "loops": _project_loops(orchestration.get("loops")),
        "roleMessageLimit": orchestration.get("roleMessageLimit"),
        "landing": _project_landing(orchestration.get("landing")),
        "qualityGate": _project_quality_gate(orchestration.get("qualityGate")),
    }


def extract_preserved_extra_args(raw_doc: Mapping[str, Any]) -> dict[str, Any]:
    """Return read-only flag-name presence map for deferred ``extraArgs`` entries."""
    orchestration = raw_doc.get("orchestration")
    if not isinstance(orchestration, dict):
        return {"roles": {}, "rolesPerLevel": {}, "harnesses": {}}
    level_flags: dict[str, dict[str, list[str]]] = {}
    raw_levels = orchestration.get("rolesPerLevel")
    if isinstance(raw_levels, dict):
        for level, roles in sorted(raw_levels.items()):
            entries = _role_extra_arg_map(roles)
            if entries:
                level_flags[level] = entries
    return {
        "roles": _role_extra_arg_map(orchestration.get("roles")),
        "rolesPerLevel": level_flags,
        "harnesses": _harness_extra_arg_map(orchestration.get("harnesses")),
    }


def extract_preserved_top_level_keys(raw_doc: Mapping[str, Any]) -> list[str]:
    """List top-level keys preserved outside ``orchestration``."""
    return sorted(key for key in raw_doc if key != "orchestration")


def extract_preserved_deferred_keys(raw_doc: Mapping[str, Any]) -> list[str]:
    """List preserved non-v1 deferred ``orchestration.*`` keys present on disk."""
    orchestration = raw_doc.get("orchestration")
    if not isinstance(orchestration, dict):
        return []
    found: list[str] = []
    for key in ("concurrency", "gateDelegation"):
        if key in orchestration:
            found.append(f"orchestration.{key}")
    loops = orchestration.get("loops")
    if isinstance(loops, dict):
        defaults = loops.get("defaults")
        if isinstance(defaults, dict):
            for key in ("complexity", "reviewerReuse"):
                if key in defaults:
                    found.append(f"orchestration.loops.defaults.{key}")
        for key in ("perLevel", "perMaster"):
            if key in loops:
                found.append(f"orchestration.loops.{key}")
    return sorted(found)


def _empty_editable_projection() -> dict[str, Any]:
    return {
        "roles": {},
        "rolesPerLevel": {},
        "spawn": {},
        "harnesses": {},
        "curatorPipeline": {},
        "loops": {"defaults": {}},
        "roleMessageLimit": None,
        "landing": {},
        "qualityGate": {},
    }


def _project_roles_map(
    raw_roles: Any,
    *,
    allow_all_roles: bool = False,
    level_filter: str | None = None,
) -> dict[str, Any]:
    if not isinstance(raw_roles, dict):
        return {}
    projected: dict[str, Any] = {}
    for raw_role, raw_row in raw_roles.items():
        if not isinstance(raw_row, dict):
            continue
        role = "investigator" if raw_role == "system-specialist" else raw_role
        if role not in EDITABLE_ROLES:
            continue
        if not allow_all_roles and EFFECTIVE_ROLE_LEVELS.get(role) != level_filter:
            continue
        entry = _project_role_row(raw_row, role=role)
        if entry:
            projected[role] = entry
    return projected


def _project_role_row(raw_row: Mapping[str, Any], *, role: str) -> dict[str, Any]:
    entry: dict[str, Any] = {}
    for field in ROLE_EDITABLE_FIELDS:
        if field not in raw_row:
            continue
        if field == "stepUp":
            if role in CAPABILITY_IDS:
                continue
            step = raw_row["stepUp"]
            if isinstance(step, dict):
                entry["stepUp"] = {
                    k: copy.deepcopy(v) for k, v in step.items() if k in STEP_UP_EDITABLE_FIELDS
                }
        else:
            entry[field] = copy.deepcopy(raw_row[field])
    return entry


def _project_spawn(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict) and "harness" in raw:
        return {"harness": raw["harness"]}
    return {}


def _project_harnesses(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    return {harness_id: {} for harness_id in sorted(raw) if isinstance(harness_id, str)}


def _project_curator_pipeline(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    result: dict[str, Any] = {}
    if "defaultProfile" in raw:
        result["defaultProfile"] = raw["defaultProfile"]
    if "profiles" in raw and isinstance(raw["profiles"], dict):
        result["profiles"] = copy.deepcopy(raw["profiles"])
    return result


def _project_loops(raw: Any) -> dict[str, Any]:
    defaults = raw.get("defaults") if isinstance(raw, dict) else None
    if isinstance(defaults, dict) and "maxRounds" in defaults:
        return {"defaults": {"maxRounds": defaults["maxRounds"]}}
    return {"defaults": {}}


def _project_landing(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict) and "commitCheckTimeoutSeconds" in raw:
        return {"commitCheckTimeoutSeconds": raw["commitCheckTimeoutSeconds"]}
    return {}


def _project_quality_gate(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    projected: dict[str, Any] = {}
    for key in ("masterFullCheck", "memoryCapBytes"):
        if key in raw:
            projected[key] = raw[key]
    return projected


def _role_extra_arg_map(raw_roles: Any) -> dict[str, list[str]]:
    if not isinstance(raw_roles, dict):
        return {}
    result: dict[str, list[str]] = {}
    for role, row in sorted(raw_roles.items()):
        flags = _extra_arg_names(row)
        if flags:
            canonical = "investigator" if role == "system-specialist" else role
            result[canonical] = flags
    return result


def _harness_extra_arg_map(raw_harnesses: Any) -> dict[str, list[str]]:
    if not isinstance(raw_harnesses, dict):
        return {}
    result: dict[str, list[str]] = {}
    for harness_id, entry in sorted(raw_harnesses.items()):
        flags = _extra_arg_names(entry)
        if flags:
            result[harness_id] = flags
    return result


def _extra_arg_names(row: Any) -> list[str]:
    if not isinstance(row, dict):
        return []
    extra = row.get("extraArgs")
    if not isinstance(extra, dict):
        return []
    return sorted(str(key) for key in extra)
