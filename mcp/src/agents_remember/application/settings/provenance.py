"""Per-field repository override and host-profile provenance extraction for settings state."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agents_remember.kernel.settings.allowlist import EDITABLE_ROLES

_PROFILE_FIELD_MAP: tuple[tuple[str, str], ...] = (
    ("provider", "harness"),
    ("model", "model"),
    ("thinkingOptionId", "effort"),
    ("modeId", "mode"),
)


def build_settings_provenance(
    repo_doc: Mapping[str, Any] | None,
    repo_path: Path | None,
    host_profiles: tuple[tuple[dict[str, Any], ...], str | None],
    *,
    repo_error: str | None = None,
) -> dict[str, Any]:
    """Assemble per-field repo-override and host-profile provenance maps."""
    profiles, read_at = host_profiles
    return {
        "repoOverrides": _repo_override_provenance(repo_doc, repo_path, repo_error=repo_error),
        "hostProfiles": _host_profile_provenance(profiles, read_at),
    }


def _repo_override_provenance(
    repo_doc: Mapping[str, Any] | None,
    repo_path: Path | None,
    *,
    repo_error: str | None = None,
) -> dict[str, Any]:
    if repo_error is not None and repo_path is not None:
        return {"source": repo_path.as_posix(), "fields": {}, "error": repo_error}
    if repo_doc is None or repo_path is None:
        return {"source": None, "fields": {}}
    orch = repo_doc.get("orchestration")
    if not isinstance(orch, dict):
        return {"source": repo_path.as_posix(), "fields": {}}
    fields: dict[str, Any] = {}
    _collect_dotted_leaves(orch, "orchestration", fields)
    return {"source": repo_path.as_posix(), "fields": fields}


def _collect_dotted_leaves(mapping: Mapping[str, Any], prefix: str, out: dict[str, Any]) -> None:
    for key, value in sorted(mapping.items()):
        path = f"{prefix}.{key}"
        if isinstance(value, dict) and value:
            _collect_dotted_leaves(value, path, out)
        else:
            out[path] = value


def _host_profile_provenance(
    profiles: tuple[dict[str, Any], ...], read_at: str | None
) -> dict[str, Any]:
    matched_by_role: dict[str, Any] = {}
    for role in sorted(EDITABLE_ROLES):
        first = next(
            (row for row in profiles if isinstance(row, dict) and row.get("name") == role), None
        )
        if first is None:
            continue
        matched_by_role[role] = {
            "profileId": first.get("id"),
            "profileName": first.get("name"),
            "fields": _profile_fields(first),
        }
    return {"readAt": read_at, "roles": matched_by_role}


def _profile_fields(profile: Mapping[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {
        role_key: profile[profile_key]
        for profile_key, role_key in _PROFILE_FIELD_MAP
        if profile.get(profile_key)
    }
    raw_features = profile.get("featureValues")
    if isinstance(raw_features, dict) and raw_features:
        fields["featureValues"] = dict(raw_features)
    raw_notes = profile.get("notes")
    if isinstance(raw_notes, str) and raw_notes.strip():
        fields["notesPresent"] = True
    return fields
