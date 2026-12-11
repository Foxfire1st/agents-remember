"""Typed frozen request objects for every multi-field curation prompt builder."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class Phase1CardPromptRequest:
    """Inputs for one Phase 1 onboarding card or overview review prompt."""

    card_rel_path: str
    is_new_card: bool
    use_targeted_hunks: bool
    existing_markdown: str | None = None
    source_diffs: dict[str, str] = field(default_factory=dict)
    judgment_anchors: list[dict[str, Any]] = field(default_factory=list)
    sidecar_references: dict[str, Any] = field(default_factory=dict)
    retry_error: str | None = None
    chunk_info: str | None = None
    shared_diff_files: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True, slots=True)
class Phase2aUnexplainedPromptRequest:
    """Inputs for one Phase 2a unexplained-hunk prompt."""

    path: str
    items: list[dict[str, Any]]
    candidate_invariants: list[dict[str, Any]]
    verified_tests: dict[str, list[str]]
    task_doc_ref: str
    shared_has_verified_tests: bool = False


@dataclass(frozen=True, slots=True)
class Phase2bSameFilePromptRequest:
    """Inputs for one Phase 2b-bis same-file screening prompt."""

    path: str
    file_diff: str
    candidate_invariants: list[dict[str, Any]]
    verified_tests: dict[str, list[str]]
    task_doc_ref: str
    chunk_info: str | None = None
    file_diff_in_shared: bool = False
    shared_has_verified_tests: bool = False


@dataclass(frozen=True, slots=True)
class Phase2bInvariantPromptRequest:
    """Inputs for one Phase 2b touched or stale invariant judgment prompt."""

    item: dict[str, Any]
    invariant_record: dict[str, Any]
    realization_entries: list[dict[str, Any]]
    verified_tests: dict[str, list[str]]
    task_doc_ref: str
    full_file_diffs: dict[str, str] = field(default_factory=dict)
    required_cover_entry_ids: list[str] = field(default_factory=list)
    escalation_trigger: str | None = None
    shared_diff_files: frozenset[str] = field(default_factory=frozenset)
    shared_has_verified_tests: bool = False


@dataclass(frozen=True, slots=True)
class Phase2bHunkMapPromptRequest:
    """Inputs for one Phase 2b non-anchor hunk map chunk prompt."""

    invariant_id: str
    chunk_index: int
    total_chunks: int
    invariant_record: dict[str, Any]
    anchors_meta: list[dict[str, Any]]
    hunks: list[dict[str, Any]]
    verified_tests: dict[str, list[str]]
    shared_has_verified_tests: bool = False


@dataclass(frozen=True, slots=True)
class Phase2bProofMapPromptRequest:
    """Inputs for one Phase 2b proof-anchor hunk map chunk prompt."""

    invariant_id: str
    chunk_index: int
    total_chunks: int
    invariant_record: dict[str, Any]
    anchors_meta: list[dict[str, Any]]
    proof_hunks_with_critical: list[dict[str, Any]]
    verified_tests: dict[str, list[str]]
    shared_has_verified_tests: bool = False


@dataclass(frozen=True, slots=True)
class Phase2bSynthesisPromptRequest:
    """Inputs for one Phase 2b map-reduce synthesis prompt."""

    item_meta: dict[str, Any]
    invariant_record: dict[str, Any]
    verbatim_hunks: list[dict[str, Any]]
    mapped_hunk_summaries: list[dict[str, Any]]
    realization_entries: list[dict[str, Any]]
    verified_tests: dict[str, list[str]]
    task_doc_ref: str
    required_cover_entry_ids: list[str] = field(default_factory=list)
    escalation_trigger: str | None = None
    shared_has_verified_tests: bool = False


@dataclass(frozen=True, slots=True)
class Phase2eResidualPromptRequest:
    """Inputs for one Phase 2e residual-closure prompt."""

    uncovered_hunks: list[dict[str, Any]]
    unassigned_new_invariants: list[dict[str, Any]]
    existing_families: list[dict[str, Any]]
    phase2b_outcomes: dict[str, Any]
    authored_entries_summary: list[dict[str, Any]]
    verified_tests: dict[str, list[str]]
    task_doc_ref: str
    shared_has_verified_tests: bool = False


@dataclass(frozen=True, slots=True)
class Phase3DependentPromptRequest:
    """Inputs for one Phase 3 dependent confirmation or deferral prompt."""

    leaf_id: str
    dependent_id: str
    document_path: str
    document_edited_in_leaf: bool
    dependent_meta: dict[str, Any]
    stands_on_targets_chunk: list[dict[str, Any]] = field(default_factory=list)
    unresolvable_links: list[dict[str, Any]] = field(default_factory=list)
    blocking_deferrals: list[dict[str, Any]] = field(default_factory=list)
    document_diff_or_excerpt: str = ""
    touched_link_diffs: dict[str, str] = field(default_factory=dict)
    chunk_info: str | None = None
    shared_diff_files: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True, slots=True)
class RepairPromptRequest:
    """Inputs for one Phase 4 or Phase 5 targeted refusal-repair prompt."""

    phase_name: str
    round_num: int
    problems: list[Any]
    affected_entries: list[dict[str, Any]] = field(default_factory=list)
    affected_records: list[dict[str, Any]] = field(default_factory=list)
    affected_history: list[dict[str, Any]] = field(default_factory=list)
    context_snippets: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Phase5CoherenceRepairRequest:
    """Inputs for one missing-candidate coherence repair prompt."""

    batch_index: int
    total_batches: int
    missing_candidates: list[dict[str, Any]]
    malformed_tuples: list[dict[str, str]]
    duplicate_tuples: list[dict[str, str]]
    changed_memory_files: list[str]
    phase_summaries: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Phase5PublishRepairRequest:
    """Inputs for one publish-refusal coherence evidence repair prompt."""

    offending_candidates: list[dict[str, Any]]
    offending_judgments: list[dict[str, Any]]
    refusal_summary: str
    refusal_detail: str
    changed_memory_files: list[str]
    phase_summaries: dict[str, Any]


__all__ = [
    "Phase1CardPromptRequest",
    "Phase2aUnexplainedPromptRequest",
    "Phase2bHunkMapPromptRequest",
    "Phase2bInvariantPromptRequest",
    "Phase2bProofMapPromptRequest",
    "Phase2bSameFilePromptRequest",
    "Phase2bSynthesisPromptRequest",
    "Phase2eResidualPromptRequest",
    "Phase3DependentPromptRequest",
    "Phase5CoherenceRepairRequest",
    "Phase5PublishRepairRequest",
    "RepairPromptRequest",
]
