"""One curated run's caller-supplied paths, bounds, and its explicit end words.

The pipeline is stateless: every path it reads or writes arrives in this configuration, and no
artifact is placed anywhere else. A ``StopReason`` names the guard that ended a run so a receipt
can carry the one end word rather than a second description.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Final

#: A single synthesis below this many tokens cannot hold a reviewable realization of the chunk.
VERBATIM_SYNTH_FLOOR: Final[int] = 64_000
#: A synthesis above this many tokens is split instead of handed to one call.
VERBATIM_SYNTH_CEILING: Final[int] = 160_000
#: Headroom kept beside the reply when a configured window is scaled up.
VERBATIM_SYNTH_HEADROOM: Final[int] = 32_768

SLICE_TOKEN_CAP: Final[int] = 48_000
CHUNK_TOKEN_TARGET: Final[int] = 32_000
LEAF_SHARED_PREFIX_TOKEN_CAP: Final[int] = 12_000
GEN_FILE_SUMMARY_TOKEN_CAP: Final[int] = 6_000
LOCKFILE_SUMMARY_TOKEN_CAP: Final[int] = 2_500
TARGETED_CARD_EDIT_THRESHOLD_BYTES: Final[int] = 4_096
MAX_REPAIR_ROUNDS_P4: Final[int] = 4
MAX_REPAIR_ROUNDS_P5: Final[int] = 3
MAX_COHERENCE_BATCH_SIZE: Final[int] = 20
MAX_CARD_ANCHOR_RETRIES: Final[int] = 2
MAX_MONOTONIC_ANCHOR_ROUNDS: Final[int] = 5

STRICT_HANDOFF_KEYS: Final[tuple[str, str, str]] = ("entries", "records", "history")

INVARIANT_KEEPABLE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "title",
        "statement",
        "applicability",
        "conditions",
        "exclusions",
        "supersedes",
        "admission",
    }
)
FAMILY_KEEPABLE_FIELDS: Final[frozenset[str]] = frozenset(
    {"title", "guarantee", "members", "routes", "admission"}
)

#: The registered worklist item kinds this pipeline routes, mapped to their owning phase.
SUPPORTED_ITEM_KINDS: Final[dict[str, str]] = {
    "onboarding_trace": "phase1_cards",
    "unexplained_file": "phase2a_unexplained",
    "unexplained_hunk": "phase2a_unexplained",
    "touched_invariant": "phase2b_invariants",
    "stale_invariant": "phase2b_invariants",
    "unassigned_invariant": "phase2c_families",
    "reached_family": "phase2c_families",
    "family_route_condition": "phase2c_families",
    "touched_record": "phase2d_other",
    "weakness_anchor": "phase2d_other",
    "reconsideration_candidate": "phase2d_other",
    "link_target": "phase2d_other",
    "planned_untouched": "phase2d_other",
    "consolidation_target": "phase2d_other",
    "changed_document": "phase3_dependents",
}

#: The four skill documents the reviewer prompt is built from, read verbatim from package data.
PINNED_SKILL_FILES: Final[tuple[str, ...]] = (
    "templates/curator-handoff-ingestion.md",
    "reference/curator/coherence-judgments.md",
    "reference/curator/card-formats-and-citations.md",
    "reference/curator/worklist.md",
)


class StopReason(StrEnum):
    """Every explicit end word a curated run can carry."""

    CLOSED = "closed"
    REPAIR_EXHAUSTED_P4 = "repair_exhausted_p4"
    MQC_REPAIR_EXHAUSTED_P5 = "mqc_repair_exhausted_p5"
    SLICE_OVERFLOW = "slice_overflow"
    UNMAPPED_WORKLIST_KIND = "unmapped_worklist_kind"
    SCHEMA_OR_REGISTRY_DRIFT = "schema_or_registry_drift"
    ANCHOR_RETRY_EXHAUSTED = "anchor_retry_exhausted"
    LLM_SCHEMA_INVALID = "llm_schema_invalid"
    BACKEND_ERROR = "backend_error"
    COMMIT_HEADROOM_LOW = "commit_headroom_low"
    SKIPPED_PHASE4_5 = "skipped_phase4_5"


#: The curated model vocabulary's one successful end word, and its failure words.
MODEL_STOP_WORDS: Final[dict[StopReason, str]] = {
    StopReason.CLOSED: "completed",
    StopReason.SLICE_OVERFLOW: "slice_overflow",
    StopReason.ANCHOR_RETRY_EXHAUSTED: "anchor_retry_exhausted",
    StopReason.LLM_SCHEMA_INVALID: "llm_schema_invalid",
    StopReason.SCHEMA_OR_REGISTRY_DRIFT: "backend_error",
    StopReason.BACKEND_ERROR: "backend_error",
    StopReason.REPAIR_EXHAUSTED_P4: "gate_failed",
    StopReason.MQC_REPAIR_EXHAUSTED_P5: "gate_failed",
    StopReason.COMMIT_HEADROOM_LOW: "stall_limit",
    StopReason.UNMAPPED_WORKLIST_KIND: "gate_failed",
    StopReason.SKIPPED_PHASE4_5: "skipped_phase4_5",
}


class HarnessAbort(Exception):
    """A fail-closed end carrying the guard that stopped the run and an operator-legible detail."""

    def __init__(self, stop_reason: StopReason, detail: str) -> None:
        super().__init__(detail)
        self.stop_reason = stop_reason
        self.detail = detail


@dataclass(frozen=True, slots=True)
class PipelineLLMSettings:
    """Bounds a model call obeys; the backend owns transport and retries."""

    slice_token_cap: int = SLICE_TOKEN_CAP
    chunk_token_target: int = CHUNK_TOKEN_TARGET
    max_tokens: int = 16_384
    server_max_context: int | None = None
    pin_leaf_prefix: bool = True
    leaf_shared_prefix_token_cap: int = LEAF_SHARED_PREFIX_TOKEN_CAP
    enable_reasoning_budgets: bool = False
    phase_reasoning_budgets: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PipelineARSettings:
    """The repository identity and coordination root the in-process bridge answers for."""

    repo_id: str
    coordination_root: Path | None = None


@dataclass(frozen=True, slots=True)
class PipelineConfig:
    """One leaf's caller-supplied run: paths, authorization, bounds and repair limits."""

    contract_path: Path
    code_root: Path
    memory_root: Path
    out_dir: Path
    config_path: Path
    ar: PipelineARSettings
    llm: PipelineLLMSettings = field(default_factory=PipelineLLMSettings)
    authorization_ref: str = "admitted-curation"
    max_repair_rounds_p4: int = MAX_REPAIR_ROUNDS_P4
    max_repair_rounds_p5: int = MAX_REPAIR_ROUNDS_P5
    max_coherence_batch_size: int = MAX_COHERENCE_BATCH_SIZE
    max_card_anchor_retries: int = MAX_CARD_ANCHOR_RETRIES
    max_monotonic_anchor_rounds: int = MAX_MONOTONIC_ANCHOR_ROUNDS
    verify_pinned_commit: bool = False
    pinned_skill_root: Path | None = None
    skip_phase4_5: bool = False

    @property
    def mcp(self) -> PipelineARSettings:
        """The repository identity, under the name the phase bodies read it by."""

        return self.ar

    def __post_init__(self) -> None:
        for name in ("contract_path", "code_root", "memory_root", "out_dir", "config_path"):
            value = Path(getattr(self, name))
            if not value.is_absolute():
                raise ValueError(f"PipelineConfig.{name} must be an absolute caller-supplied path")
        if not str(self.authorization_ref).strip():
            raise ValueError(
                "PipelineConfig.authorization_ref must name the admitted authorization"
            )


def compute_phase2b_verbatim_synth_cap(
    *,
    compact_cap: int,
    server_max_context: int | None,
    max_tokens: int,
    concurrency: int = 1,
) -> int:
    """Scale the verbatim synthesis cap up to the window while keeping the compaction floor."""

    if server_max_context is None or server_max_context <= 0:
        return compact_cap
    per_slot_ctx = server_max_context // max(1, concurrency)
    return max(
        compact_cap,
        min(
            VERBATIM_SYNTH_CEILING,
            per_slot_ctx - max_tokens - VERBATIM_SYNTH_HEADROOM,
        ),
    )
