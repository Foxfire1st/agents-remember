"""Application service for Dashboard Settings state, dry-run validation, and atomic save."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.application.settings.app_projection import project_app_settings
from agents_remember.application.settings.catalog_validation import validate_against_catalog
from agents_remember.application.settings.curator_validation import (
    validate_candidate_curator_profiles,
)
from agents_remember.application.settings.dirfd_writer import atomic_write_user_settings
from agents_remember.application.settings.errors import SettingsServiceError
from agents_remember.application.settings.locks import settings_write_lock
from agents_remember.application.settings.provenance import build_settings_provenance
from agents_remember.application.settings.readonly_reader import (
    ReadonlySettingsSnapshot,
    read_user_settings_readonly,
)
from agents_remember.errors import HostCallFailure
from agents_remember.install.runtime import user_settings_protection_report
from agents_remember.kernel._agentic_settings_core import (
    AgenticSettingsError,
    agentic_settings_path,
)
from agents_remember.kernel.agentic_settings import validate_agentic_settings_layers
from agents_remember.kernel.primitives.runtime_config import ConfigError, McpRuntimeConfig
from agents_remember.kernel.primitives.user_settings_location import (
    UserSettingsLocationError,
    require_user_settings_path,
)
from agents_remember.kernel.settings.allowlist import (
    PatchOperation,
    PatchRefusalError,
)
from agents_remember.kernel.settings.patcher import apply_settings_operations
from agents_remember.kernel.settings.projection import (
    extract_preserved_deferred_keys,
    extract_preserved_extra_args,
    extract_preserved_top_level_keys,
    project_editable_settings,
)
from agents_remember.kernel.settings.validation import (
    DeferredExtraArgsConflict,
    RepoLayerInput,
    ValidationIssue,
    validate_candidate_document,
)
from agents_remember.models.settings.ports import CatalogSnapshot, SettingsHostPort
from agents_remember.models.settings.requests import (
    SettingsPatchOperationDTO,
    SettingsSaveRequestDTO,
    SettingsValidateRequestDTO,
)
from agents_remember.models.settings.responses import (
    DeferredExtraArgsConflictDTO,
    SettingsIssueDTO,
    SettingsProtectionDTO,
    SettingsSaveResponseDTO,
    SettingsStateResponseDTO,
    SettingsValidateResponseDTO,
)


def get_settings_state(
    config: McpRuntimeConfig,
    host_adapter: SettingsHostPort,
    *,
    repo_id: str | None = None,
    write_token: str | None = None,
) -> SettingsStateResponseDTO:
    """Build strictly write-free, chmod-free settings state and provenance."""
    repo_path = _resolve_repo_path(config, repo_id)
    target_path = _require_user_path(config)
    liveness = host_adapter.check_liveness(config)
    snapshot = read_user_settings_readonly(target_path)
    repo_read = _read_repo_doc_readonly(repo_path)
    load_error = _join_errors(snapshot.load_error, repo_read.error)
    unused_keys: list[str] = []
    if load_error is None:
        try:
            parsed = validate_agentic_settings_layers(
                snapshot.document if snapshot.exists else None,
                target_path,
                repo_data=repo_read.document,
                repo_source=repo_path,
                emit_alias_warnings=False,
            )
            unused_keys = list(parsed.unused_keys)
        except AgenticSettingsError as error:
            load_error = str(error)

    host_profiles = _safe_host_profiles(config, host_adapter, host_online=liveness.online)
    provenance = build_settings_provenance(
        repo_read.document, repo_path, host_profiles, repo_error=repo_read.error
    )
    return SettingsStateResponseDTO(
        ok=True,
        userPath=target_path.as_posix(),
        fileExists=snapshot.exists,
        etag=snapshot.etag,
        hostOnline=liveness.online,
        hostStatusDetail=liveness.detail,
        protection=_protection_dto(),
        settings=project_editable_settings(snapshot.document),
        preservedExtraArgs=extract_preserved_extra_args(snapshot.document),
        preservedTopLevelKeys=extract_preserved_top_level_keys(snapshot.document),
        preservedDeferredKeys=extract_preserved_deferred_keys(snapshot.document),
        unusedKeys=unused_keys,
        loadError=load_error,
        repoId=repo_id,
        availableRepos=list(config.allowed_repo_ids),
        provenance=provenance,
        appSettings=project_app_settings(config),
        writeToken=write_token,
    )


def validate_settings_patch(
    config: McpRuntimeConfig,
    host_adapter: SettingsHostPort,
    request: SettingsValidateRequestDTO,
) -> SettingsValidateResponseDTO:
    """Strictly write-free, chmod-free dry-run validation and diff preview."""
    repo_path = _resolve_repo_path(config, request.repo_id)
    target_path = _require_user_path(config)
    liveness = host_adapter.check_liveness(config)
    snapshot = read_user_settings_readonly(target_path)
    if snapshot.load_error is not None:
        return SettingsValidateResponseDTO(
            ok=True,
            valid=False,
            hostOnline=liveness.online,
            fieldErrors=[
                SettingsIssueDTO(
                    path="orchestration",
                    code="settings-corrupt",
                    message=snapshot.load_error,
                    severity="error",
                )
            ],
        )
    if request.expected_etag != snapshot.etag:
        raise SettingsServiceError(
            409,
            "settings-modified-externally",
            "settings file changed on disk since it was last read; reload and retry",
            payload={"currentEtag": snapshot.etag},
        )
    repo_read = _read_repo_doc_readonly(repo_path)
    catalog = _read_validation_catalog(config, host_adapter, host_online=liveness.online)
    response, _ = _evaluate_patch_with_doc(
        _PatchEvalInput(
            config=config,
            host_adapter=host_adapter,
            catalog=catalog,
            target_path=target_path,
            snapshot=snapshot,
            operations=request.operations,
            repo_layer=RepoLayerInput(document=repo_read.document, source=repo_path),
            repo_error=repo_read.error,
            host_online=liveness.online,
        )
    )
    return response


def save_settings_patch(
    config: McpRuntimeConfig,
    host_adapter: SettingsHostPort,
    request: SettingsSaveRequestDTO,
    *,
    write_token: str | None = None,
) -> SettingsSaveResponseDTO:
    """Lock, verify live host reachability, validate strictly, and atomically write."""
    repo_path = _resolve_repo_path(config, request.repo_id)
    target_path = _require_user_path(config)
    repo_read = _read_repo_doc_readonly(repo_path)

    with settings_write_lock(target_path):
        liveness = host_adapter.check_liveness(config)
        if not liveness.online:
            raise SettingsServiceError(
                503,
                "settings-host-offline",
                "Host is offline — settings are locked until the host is back."
                + (f" ({liveness.detail})" if liveness.detail else ""),
            )
        catalog = host_adapter.read_catalog(config, saved_only=False, refresh=False)

        def prepare(base_doc: dict[str, Any], file_exists: bool, current_etag: str | None) -> bytes:
            snap = ReadonlySettingsSnapshot(
                exists=file_exists, etag=current_etag, document=base_doc
            )
            validation, candidate_doc = _evaluate_patch_with_doc(
                _PatchEvalInput(
                    config=config,
                    host_adapter=host_adapter,
                    catalog=catalog,
                    target_path=target_path,
                    snapshot=snap,
                    operations=request.operations,
                    repo_layer=RepoLayerInput(document=repo_read.document, source=repo_path),
                    repo_error=repo_read.error,
                    host_online=True,
                )
            )
            if not validation.valid or candidate_doc is None:
                raise SettingsServiceError(
                    422,
                    "settings-validation-failed",
                    "Candidate settings failed validation; nothing was written.",
                    payload={
                        "validation": validation.model_dump(
                            mode="json", by_alias=True, exclude_none=False
                        )
                    },
                )
            return (json.dumps(candidate_doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

        try:
            outcome = atomic_write_user_settings(
                target_path,
                expected_etag=request.expected_etag,
                prepare_candidate=prepare,
            )
        except SettingsServiceError as error:
            if error.code == "settings-modified-externally":
                fresh = get_settings_state(
                    config, host_adapter, repo_id=request.repo_id, write_token=write_token
                )
                error.payload["state"] = fresh.model_dump(mode="json", by_alias=True)
            raise

        fresh_state = get_settings_state(
            config, host_adapter, repo_id=request.repo_id, write_token=write_token
        )
        return SettingsSaveResponseDTO(
            ok=True,
            saved=True,
            etag=outcome.new_etag,
            state=fresh_state,
            durabilityWarning=outcome.durability_warning,
            protectionRestoreError=outcome.protection_restore_error,
        )


@dataclass(frozen=True, slots=True)
class _RepoReadResult:
    document: dict[str, Any] | None
    error: str | None


@dataclass(frozen=True, slots=True)
class _PatchEvalInput:
    config: McpRuntimeConfig
    host_adapter: SettingsHostPort
    catalog: CatalogSnapshot
    target_path: Path
    snapshot: ReadonlySettingsSnapshot
    operations: list[SettingsPatchOperationDTO]
    repo_layer: RepoLayerInput
    repo_error: str | None
    host_online: bool


def _evaluate_patch_with_doc(
    ctx: _PatchEvalInput,
) -> tuple[SettingsValidateResponseDTO, dict[str, Any] | None]:
    kernel_ops = [
        PatchOperation(op=item.op, path=tuple(item.path), value=item.value)
        for item in ctx.operations
    ]
    try:
        patched = apply_settings_operations(ctx.snapshot.document, kernel_ops)
    except PatchRefusalError as error:
        return (
            SettingsValidateResponseDTO(
                ok=True,
                valid=False,
                hostOnline=ctx.host_online,
                fieldErrors=[
                    SettingsIssueDTO(
                        path=error.path,
                        code=error.code,
                        message=error.detail,
                        severity="error",
                    )
                ],
            ),
            None,
        )

    kernel_result = validate_candidate_document(
        ctx.snapshot.document,
        patched.document,
        ctx.target_path,
        repo_layer=ctx.repo_layer,
        file_exists=ctx.snapshot.exists,
    )
    field_errors = [_issue_dto(item) for item in kernel_result.field_errors]
    if ctx.repo_error is not None:
        field_errors.insert(
            0,
            SettingsIssueDTO(
                path="orchestration",
                code="repo-settings-corrupt",
                message=ctx.repo_error,
                severity="error",
            ),
        )
    curator_errors = list(validate_candidate_curator_profiles(ctx.config, kernel_result.settings))
    _append_unique_issues(field_errors, curator_errors)

    catalog_outcome = validate_against_catalog(
        ctx.config, ctx.host_adapter, ctx.catalog, ctx.snapshot.document, patched.document
    )
    deferred = [_deferred_dto(item) for item in kernel_result.deferred_extra_args_conflicts]
    valid = not field_errors and not catalog_outcome.catalog_errors and not deferred
    return (
        SettingsValidateResponseDTO(
            ok=True,
            valid=valid,
            hostOnline=ctx.host_online,
            fieldErrors=field_errors,
            catalogErrors=list(catalog_outcome.catalog_errors),
            catalogWarnings=list(catalog_outcome.catalog_warnings),
            dependentClears=list(catalog_outcome.dependent_clears),
            deferredExtraArgsConflicts=deferred,
            diffText=kernel_result.diff_text,
            changedPaths=list(patched.changed_paths),
        ),
        patched.document,
    )


def _require_user_path(config: McpRuntimeConfig) -> Path:
    try:
        return require_user_settings_path(config.coordination_root)
    except UserSettingsLocationError as error:
        raise SettingsServiceError(
            409,
            "settings-location-upgrade-required",
            str(error),
        ) from error


def _resolve_repo_path(config: McpRuntimeConfig, repo_id: str | None) -> Path | None:
    if repo_id is None:
        return None
    scope = config.repositories.get(repo_id)
    if scope is None:
        raise SettingsServiceError(
            400,
            "unknown-repository",
            f"unknown repository id {repo_id!r}; configured: {', '.join(config.allowed_repo_ids) or '(none)'}",
        )
    return agentic_settings_path(scope.path)


def _read_repo_doc_readonly(repo_path: Path | None) -> _RepoReadResult:
    if repo_path is None or (not repo_path.exists() and not repo_path.is_symlink()):
        return _RepoReadResult(document=None, error=None)
    if not repo_path.is_file():
        return _RepoReadResult(
            document=None,
            error=f"repository settings path {repo_path} is not a regular file",
        )
    try:
        data = json.loads(repo_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        return _RepoReadResult(
            document=None,
            error=f"cannot parse repository settings JSON at {repo_path}: {error}",
        )
    if not isinstance(data, dict):
        return _RepoReadResult(
            document=None,
            error=f"repository settings at {repo_path} must hold a JSON object",
        )
    return _RepoReadResult(document=data, error=None)


def _join_errors(first: str | None, second: str | None) -> str | None:
    if first and second:
        return f"{first}; {second}"
    return first or second


def _read_validation_catalog(
    config: McpRuntimeConfig, host_adapter: SettingsHostPort, *, host_online: bool
) -> CatalogSnapshot:
    return host_adapter.read_catalog(config, saved_only=not host_online, refresh=False)


def _safe_host_profiles(
    config: McpRuntimeConfig, host_adapter: SettingsHostPort, *, host_online: bool
) -> tuple[tuple[dict[str, Any], ...], str | None]:
    if not host_online:
        return (), None
    try:
        return host_adapter.read_role_profiles(config)
    except (HostCallFailure, ConfigError, OSError):
        return (), None


def _protection_dto() -> SettingsProtectionDTO:
    report = user_settings_protection_report()
    return SettingsProtectionDTO(
        userPath=str(report["userPath"]),
        fileExists=bool(report["fileExists"]),
        fileOpen=bool(report["fileOpen"]),
        folderOpen=bool(report["folderOpen"]),
        closeCommand=str(report["closeCommand"]),
        editCommand=str(report["editCommand"]),
    )


def _issue_dto(issue: ValidationIssue) -> SettingsIssueDTO:
    return SettingsIssueDTO(
        path=issue.path,
        code=issue.code,
        message=issue.message,
        severity=issue.severity,
    )


def _deferred_dto(item: DeferredExtraArgsConflict) -> DeferredExtraArgsConflictDTO:
    return DeferredExtraArgsConflictDTO(
        path=item.path,
        role=item.role,
        level=item.level,
        targetHarness=item.target_harness,
        flagNames=list(item.flag_names),
        code=item.code,
        message=item.message,
    )


def _append_unique_issues(target: list[SettingsIssueDTO], extras: list[SettingsIssueDTO]) -> None:
    seen = {(item.path, item.code) for item in target}
    for item in extras:
        key = (item.path, item.code)
        if key not in seen:
            target.append(item)
            seen.add(key)
