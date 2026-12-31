"""Application-layer live catalog checks for candidate user settings."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from agents_remember.application.settings.catalog_row_checks import (
    CatalogSink,
    CatalogView,
    ModelOptionsMemo,
    RowCatalogChecker,
    RowCheckInput,
    as_dict,
    opt_str,
    str_eq_ci,
)
from agents_remember.kernel._agentic_settings_core import CURATOR_PIPELINE_HARNESS
from agents_remember.kernel.primitives.named_choices import named as match_choice
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.kernel.settings.allowlist import EDITABLE_ROLES
from agents_remember.models.settings.ports import CatalogSnapshot, SettingsHostPort
from agents_remember.models.settings.responses import DependentClearDTO, SettingsIssueDTO


@dataclass(frozen=True, slots=True)
class CatalogValidationOutcome:
    """Structured catalog errors, non-blocking warnings, and dependent clears."""

    catalog_errors: tuple[SettingsIssueDTO, ...]
    catalog_warnings: tuple[SettingsIssueDTO, ...]
    dependent_clears: tuple[DependentClearDTO, ...]


def validate_against_catalog(
    config: McpRuntimeConfig,
    host_adapter: SettingsHostPort,
    catalog: CatalogSnapshot,
    base_doc: Mapping[str, Any],
    candidate_doc: Mapping[str, Any],
) -> CatalogValidationOutcome:
    """Validate candidate settings against known host catalog offerings without blanket bypass."""
    sink = CatalogSink(errors=[], warnings=[], clears=[])
    providers_known = _providers_known(catalog)
    agents = tuple(agent for agent in catalog.agents if agent.get("id") != CURATOR_PIPELINE_HARNESS)
    memo = ModelOptionsMemo(config, host_adapter, host_online=catalog.host_online)

    base_orch = as_dict(base_doc.get("orchestration"))
    cand_orch = as_dict(candidate_doc.get("orchestration"))
    base_spawn = _spawn_harness(base_orch)
    cand_spawn = _spawn_harness(cand_orch)

    if cand_spawn is not None and providers_known and match_choice(agents, cand_spawn) is None:
        sink.record(
            active=(cand_spawn != base_spawn),
            path="orchestration.spawn.harness",
            code="harness-not-offered",
            message=f"Host does not offer spawn harness {cand_spawn!r}.",
        )

    checker = RowCatalogChecker(
        CatalogView(agents=agents, providers_known=providers_known, memo=memo),
        sink,
    )
    _check_flat_roles(checker, base_orch, cand_orch, base_spawn, cand_spawn)
    _check_level_roles(checker, base_orch, cand_orch, base_spawn, cand_spawn)
    return CatalogValidationOutcome(
        catalog_errors=tuple(sink.errors),
        catalog_warnings=tuple(sink.warnings),
        dependent_clears=tuple(sink.clears),
    )


def _check_flat_roles(
    checker: RowCatalogChecker,
    base_orch: Mapping[str, Any],
    cand_orch: Mapping[str, Any],
    base_spawn: str | None,
    cand_spawn: str | None,
) -> None:
    base_roles = _normalized_roles(as_dict(base_orch.get("roles")))
    cand_roles = _normalized_roles(as_dict(cand_orch.get("roles")))
    for role, cand_row in sorted(cand_roles.items()):
        if role not in EDITABLE_ROLES:
            continue
        base_row = base_roles.get(role, {})
        base_h = opt_str(base_row.get("harness")) or base_spawn
        cand_h = opt_str(cand_row.get("harness")) or cand_spawn
        checker.check_row(
            RowCheckInput(
                prefix=f"orchestration.roles.{role}",
                role=role,
                base_row=base_row,
                cand_row=cand_row,
                base_harness=base_h,
                cand_harness=cand_h,
            )
        )
        _check_step_up_if_present(
            checker,
            prefix=f"orchestration.roles.{role}.stepUp",
            role=role,
            base_parent=(base_row, base_h, base_spawn, opt_str(base_row.get("model"))),
            cand_parent=(cand_row, cand_h, cand_spawn, opt_str(cand_row.get("model"))),
        )


def _check_level_roles(
    checker: RowCatalogChecker,
    base_orch: Mapping[str, Any],
    cand_orch: Mapping[str, Any],
    base_spawn: str | None,
    cand_spawn: str | None,
) -> None:
    base_roles = _normalized_roles(as_dict(base_orch.get("roles")))
    cand_roles = _normalized_roles(as_dict(cand_orch.get("roles")))
    base_levels = as_dict(base_orch.get("rolesPerLevel"))
    cand_levels = as_dict(cand_orch.get("rolesPerLevel"))
    for level, raw_cand_level in sorted(cand_levels.items()):
        cand_level_roles = _normalized_roles(as_dict(raw_cand_level))
        base_level_roles = _normalized_roles(as_dict(base_levels.get(level)))
        for role, cand_row in sorted(cand_level_roles.items()):
            if role not in EDITABLE_ROLES:
                continue
            base_row = base_level_roles.get(role, {})
            flat_base_row = base_roles.get(role, {})
            flat_base_h = opt_str(flat_base_row.get("harness")) or base_spawn
            flat_cand_row = cand_roles.get(role, {})
            flat_cand_h = opt_str(flat_cand_row.get("harness")) or cand_spawn
            base_h = opt_str(base_row.get("harness")) or flat_base_h
            cand_h = opt_str(cand_row.get("harness")) or flat_cand_h
            base_inherited_model = (
                opt_str(flat_base_row.get("model")) if str_eq_ci(base_h, flat_base_h) else None
            )
            inherited_model = (
                opt_str(flat_cand_row.get("model")) if str_eq_ci(cand_h, flat_cand_h) else None
            )
            checker.check_row(
                RowCheckInput(
                    prefix=f"orchestration.rolesPerLevel.{level}.{role}",
                    role=role,
                    base_row=base_row,
                    cand_row=cand_row,
                    base_harness=base_h,
                    cand_harness=cand_h,
                    base_inherited_model=base_inherited_model,
                    inherited_model=inherited_model,
                )
            )
            _check_step_up_if_present(
                checker,
                prefix=f"orchestration.rolesPerLevel.{level}.{role}.stepUp",
                role=role,
                base_parent=(
                    base_row,
                    base_h,
                    base_spawn,
                    opt_str(base_row.get("model")) or base_inherited_model,
                ),
                cand_parent=(
                    cand_row,
                    cand_h,
                    cand_spawn,
                    opt_str(cand_row.get("model")) or inherited_model,
                ),
            )


def _check_step_up_if_present(
    checker: RowCatalogChecker,
    *,
    prefix: str,
    role: str,
    base_parent: tuple[Mapping[str, Any], str | None, str | None, str | None],
    cand_parent: tuple[Mapping[str, Any], str | None, str | None, str | None],
) -> None:
    cand_row, cand_parent_h, cand_spawn, effective_parent_model = cand_parent
    cand_step = as_dict(cand_row.get("stepUp"))
    if not cand_step:
        return
    base_row, base_parent_h, base_spawn, base_parent_model = base_parent
    base_step = as_dict(base_row.get("stepUp"))
    base_step_h = _step_up_harness(base_step, base_parent_h, base_spawn)
    cand_step_h = _step_up_harness(cand_step, cand_parent_h, cand_spawn)
    base_inherited_model = base_parent_model if str_eq_ci(base_step_h, base_parent_h) else None
    inherited_model = effective_parent_model if str_eq_ci(cand_step_h, cand_parent_h) else None
    checker.check_row(
        RowCheckInput(
            prefix=prefix,
            role=role,
            base_row=base_step,
            cand_row=cand_step,
            base_harness=base_step_h,
            cand_harness=cand_step_h,
            base_inherited_model=base_inherited_model,
            inherited_model=inherited_model,
            is_step_up=True,
        )
    )


def _step_up_harness(
    step: Mapping[str, Any], parent_harness: str | None, spawn_harness: str | None
) -> str | None:
    direct = opt_str(step.get("harness"))
    if direct is not None:
        return direct
    return spawn_harness if parent_harness == CURATOR_PIPELINE_HARNESS else parent_harness


def _providers_known(catalog: CatalogSnapshot) -> bool:
    return catalog.discovery.get("source") != "unknown" and (
        bool(catalog.agents) or catalog.discovery.get("source") in ("fresh", "saved")
    )


def _normalized_roles(raw_roles: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        ("investigator" if key == "system-specialist" else key): value
        for key, value in raw_roles.items()
        if isinstance(value, dict)
    }


def _spawn_harness(orch: Mapping[str, Any]) -> str | None:
    return opt_str(as_dict(orch.get("spawn")).get("harness"))
