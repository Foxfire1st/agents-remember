"""Pure user-settings path-operation policy, verbatim patcher, and validation seam."""

from __future__ import annotations

from agents_remember.kernel.settings.allowlist import (
    CURATOR_PROFILE_EDITABLE_FIELDS,
    EDITABLE_ROLES,
    EFFECTIVE_ROLE_LEVELS,
    ROLE_EDITABLE_FIELDS,
    STEP_UP_EDITABLE_FIELDS,
    WORKFLOW_ALLOWED_PATHS,
    PatchOperation,
    PatchRefusalError,
    validate_operation,
    validate_operation_batch,
)
from agents_remember.kernel.settings.patcher import (
    PatchResult,
    apply_settings_operations,
)
from agents_remember.kernel.settings.projection import (
    extract_preserved_deferred_keys,
    extract_preserved_extra_args,
    extract_preserved_top_level_keys,
    project_editable_settings,
    render_settings_diff,
)
from agents_remember.kernel.settings.prompt_budget import (
    MIN_PROMPT_BUDGET_TOKENS,
    PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS,
    compute_curator_prompt_budget,
)
from agents_remember.kernel.settings.validation import (
    DeferredExtraArgsConflict,
    KernelValidationResult,
    RepoLayerInput,
    ValidationIssue,
    check_curator_profile_references,
    detect_deferred_extra_args_conflicts,
    has_empty_instruction_overwrite,
    validate_candidate_document,
)

__all__ = [
    "CURATOR_PROFILE_EDITABLE_FIELDS",
    "EDITABLE_ROLES",
    "EFFECTIVE_ROLE_LEVELS",
    "MIN_PROMPT_BUDGET_TOKENS",
    "PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS",
    "ROLE_EDITABLE_FIELDS",
    "STEP_UP_EDITABLE_FIELDS",
    "WORKFLOW_ALLOWED_PATHS",
    "DeferredExtraArgsConflict",
    "KernelValidationResult",
    "PatchOperation",
    "PatchRefusalError",
    "PatchResult",
    "RepoLayerInput",
    "ValidationIssue",
    "apply_settings_operations",
    "check_curator_profile_references",
    "compute_curator_prompt_budget",
    "detect_deferred_extra_args_conflicts",
    "extract_preserved_deferred_keys",
    "extract_preserved_extra_args",
    "extract_preserved_top_level_keys",
    "has_empty_instruction_overwrite",
    "project_editable_settings",
    "render_settings_diff",
    "validate_candidate_document",
    "validate_operation",
    "validate_operation_batch",
]
