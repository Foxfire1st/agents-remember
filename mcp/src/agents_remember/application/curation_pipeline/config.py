"""Caller-supplied pipeline configuration, closed item-kind routing, and explicit stop words.

The pipeline reads every context/output/batch bound directly from its model backend
(``backend.prompt_budget()``, ``backend.default_max_tokens``, ``backend.max_items_per_batch``)
and never duplicates context ceilings here. Every path is caller-supplied and absolute.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Protocol

#: Existing cards larger than 40 KB must be edited via targeted ``{find, replace}`` hunks.
LARGE_CARD_THRESHOLD_BYTES: Final[int] = 40_960
DEFAULT_MAX_REPAIR_ROUNDS: Final[int] = 2
DEFAULT_MAX_CARD_REPAIR_ROUNDS: Final[int] = 2

STRICT_HANDOFF_KEYS: Final[tuple[str, str, str]] = ("entries", "records", "history")

#: All 15 registered worklist item kinds mapped to their owning stage.
SUPPORTED_ITEM_KINDS: Final[dict[str, str]] = {
    "onboarding_trace": "stage1_cards",
    "unexplained_file": "stage2a_knowledge",
    "unexplained_hunk": "stage2a_knowledge",
    "touched_invariant": "stage2a_knowledge",
    "stale_invariant": "stage2a_knowledge",
    "unassigned_invariant": "stage2b_families_dependents",
    "reached_family": "stage2b_families_dependents",
    "family_route_condition": "stage2b_families_dependents",
    "changed_document": "stage2b_families_dependents",
    "touched_record": "stage2b_families_dependents",
    "weakness_anchor": "stage2b_families_dependents",
    "reconsideration_candidate": "stage2b_families_dependents",
    "link_target": "stage2b_families_dependents",
    "planned_untouched": "stage2b_families_dependents",
    "consolidation_target": "stage2b_families_dependents",
}


class StopReason(StrEnum):
    """Every explicit end word a curated run can carry."""

    CLOSED = "closed"
    REPAIR_EXHAUSTED = "repair_exhausted"
    MQC_REPAIR_EXHAUSTED = "mqc_repair_exhausted"
    REPAIR_NO_PROGRESS = "repair_no_progress"
    REPAIR_TARGET_VIOLATION = "repair_target_violation"
    CHECKPOINT_DRIFT = "checkpoint_drift"
    SLICE_OVERFLOW = "slice_overflow"
    UNMAPPED_WORKLIST_KIND = "unmapped_worklist_kind"
    SCHEMA_OR_REGISTRY_DRIFT = "schema_or_registry_drift"
    ANCHOR_RETRY_EXHAUSTED = "anchor_retry_exhausted"
    LLM_SCHEMA_INVALID = "llm_schema_invalid"
    BACKEND_ERROR = "backend_error"
    PERMISSION_REFUSED = "permission_refused"


MODEL_STOP_WORDS: Final[dict[StopReason, str]] = {
    StopReason.CLOSED: "completed",
    StopReason.SLICE_OVERFLOW: "slice_overflow",
    StopReason.ANCHOR_RETRY_EXHAUSTED: "anchor_retry_exhausted",
    StopReason.LLM_SCHEMA_INVALID: "llm_schema_invalid",
    StopReason.SCHEMA_OR_REGISTRY_DRIFT: "backend_error",
    StopReason.BACKEND_ERROR: "backend_error",
    StopReason.PERMISSION_REFUSED: "permission_refused",
    StopReason.REPAIR_EXHAUSTED: "gate_failed",
    StopReason.MQC_REPAIR_EXHAUSTED: "gate_failed",
    StopReason.REPAIR_NO_PROGRESS: "repair_no_progress",
    StopReason.REPAIR_TARGET_VIOLATION: "repair_target_violation",
    StopReason.CHECKPOINT_DRIFT: "checkpoint_drift",
    StopReason.UNMAPPED_WORKLIST_KIND: "gate_failed",
}


class HarnessAbort(Exception):
    """A fail-closed end carrying the guard that stopped the run and an operator-legible detail."""

    def __init__(
        self,
        stop_reason: StopReason,
        detail: str,
        *,
        overflow_kind: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.stop_reason = stop_reason
        self.detail = detail
        self.overflow_kind: str | None = overflow_kind


@dataclass(frozen=True, slots=True)
class PipelineARSettings:
    """The repository identity and coordination root the in-process bridge answers for."""

    repo_id: str
    coordination_root: Path | None = None


class PipelineEventSink(Protocol):
    """Best-effort structured observer sink for live pipeline progress rows."""

    def emit(self, event: Mapping[str, Any]) -> None: ...


def emit_pipeline_event(sink: PipelineEventSink | None, kind: str, **fields: Any) -> None:
    """Emit one observer progress event without ever allowing sink failures to abort curation."""
    if sink is None:
        return
    try:
        sink.emit({"kind": kind, **fields})
    except Exception:
        return


@dataclass(frozen=True, slots=True)
class PipelineConfig:
    """One leaf's caller-supplied run: absolute paths, authorization, and repair limits."""

    contract_path: Path
    code_root: Path
    memory_root: Path
    out_dir: Path
    config_path: Path
    ar: PipelineARSettings
    authorization_ref: str = "admitted-curation"
    max_repair_rounds: int = DEFAULT_MAX_REPAIR_ROUNDS
    max_card_repair_rounds: int = DEFAULT_MAX_CARD_REPAIR_ROUNDS
    allow_developer_raise: bool = False
    event_sink: PipelineEventSink | None = None
    writer_lease_held: bool = False

    def __post_init__(self) -> None:
        for name in ("contract_path", "code_root", "memory_root", "out_dir", "config_path"):
            value = Path(getattr(self, name))
            if not value.is_absolute():
                raise ValueError(f"PipelineConfig.{name} must be an absolute caller-supplied path")
        if not str(self.authorization_ref).strip():
            raise ValueError(
                "PipelineConfig.authorization_ref must name the admitted authorization"
            )
        if self.max_repair_rounds < 0 or self.max_card_repair_rounds < 0:
            raise ValueError("PipelineConfig repair round caps must be non-negative")


def merge_strip_roots(client: Any, cfg: PipelineConfig) -> tuple[str, ...]:
    """Combine client strip roots with the run's code, memory, and output roots in order."""
    client_roots = getattr(client, "strip_roots", ()) or ()
    return tuple(
        dict.fromkeys(
            (
                *client_roots,
                str(cfg.code_root),
                str(cfg.memory_root),
                str(cfg.out_dir),
            )
        )
    )


__all__ = [
    "DEFAULT_MAX_CARD_REPAIR_ROUNDS",
    "DEFAULT_MAX_REPAIR_ROUNDS",
    "LARGE_CARD_THRESHOLD_BYTES",
    "MODEL_STOP_WORDS",
    "STRICT_HANDOFF_KEYS",
    "SUPPORTED_ITEM_KINDS",
    "HarnessAbort",
    "PipelineARSettings",
    "PipelineConfig",
    "PipelineEventSink",
    "StopReason",
    "emit_pipeline_event",
    "merge_strip_roots",
]
