"""Caller-supplied pipeline configuration, closed item-kind routing, and explicit stop words."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, NoReturn, Protocol

LARGE_CARD_THRESHOLD_BYTES: Final[int] = 40_960
DEFAULT_MAX_REPAIR_ROUNDS: Final[int] = 2
DEFAULT_MAX_CARD_REPAIR_ROUNDS: Final[int] = 2
STRICT_HANDOFF_KEYS: Final[tuple[str, str, str]] = ("entries", "records", "history")

_S2A_K = ("unexplained_file", "unexplained_hunk", "touched_invariant", "stale_invariant")
_S2B_1 = ("unassigned_invariant", "reached_family", "family_route_condition", "changed_document")
_S2B_2 = ("touched_record", "weakness_anchor", "reconsideration_candidate", "link_target")
_S2B_K = (*_S2B_1, *_S2B_2, "planned_untouched", "consolidation_target")
SUPPORTED_ITEM_KINDS: Final[dict[str, str]] = {
    "onboarding_trace": "stage1_cards",
    **dict.fromkeys(_S2A_K, "stage2a_knowledge"),
    **dict.fromkeys(_S2B_K, "stage2b_families_dependents"),
}


class StopReason(StrEnum):
    CLOSED = "closed"
    REPAIR_EXHAUSTED = "repair_exhausted"
    MQC_REPAIR_EXHAUSTED = "mqc_repair_exhausted"
    REPAIR_NO_PROGRESS = "repair_no_progress"
    REPAIR_TARGET_VIOLATION = "repair_target_violation"
    UNSTRUCTURED_REVIEW_DIRECTIVES = "unstructured_review_directives"
    FORMAL_VERIFICATION_REQUIRED = "formal_verification_required"
    CHECKPOINT_DRIFT = "checkpoint_drift"
    SLICE_OVERFLOW = "slice_overflow"
    UNMAPPED_WORKLIST_KIND = "unmapped_worklist_kind"
    SCHEMA_OR_REGISTRY_DRIFT = "schema_or_registry_drift"
    ANCHOR_RETRY_EXHAUSTED = "anchor_retry_exhausted"
    LLM_SCHEMA_INVALID = "llm_schema_invalid"
    BACKEND_ERROR = "backend_error"
    PERMISSION_REFUSED = "permission_refused"


MODEL_STOP_WORDS: Final[dict[StopReason, str]] = {
    **{r: r.value for r in StopReason},
    StopReason.CLOSED: "completed",
    StopReason.SCHEMA_OR_REGISTRY_DRIFT: "backend_error",
    StopReason.REPAIR_EXHAUSTED: "gate_failed",
    StopReason.MQC_REPAIR_EXHAUSTED: "gate_failed",
    StopReason.UNMAPPED_WORKLIST_KIND: "gate_failed",
}


class HarnessAbort(Exception):
    def __init__(
        self, stop_reason: StopReason, detail: str, *, overflow_kind: str | None = None
    ) -> None:
        super().__init__(detail)
        self.stop_reason, self.detail, self.overflow_kind = stop_reason, detail, overflow_kind


def abort(stop_reason: StopReason, detail: str) -> NoReturn:
    raise HarnessAbort(stop_reason, detail)


@dataclass(frozen=True, slots=True)
class PipelineARSettings:
    repo_id: str
    coordination_root: Path | None = None


class PipelineEventSink(Protocol):
    def emit(self, event: Mapping[str, Any]) -> None: ...


def emit_pipeline_event(sink: PipelineEventSink | None, kind: str, **fields: Any) -> None:
    if sink is not None:
        try:
            sink.emit({"kind": kind, **fields})
        except Exception:
            return


@dataclass(frozen=True, slots=True)
class PipelineConfig:
    contract_path: Path
    code_root: Path
    memory_root: Path
    out_dir: Path
    config_path: Path
    ar: PipelineARSettings
    authorization_ref: str = "admitted-curation"
    max_repair_rounds: int = DEFAULT_MAX_REPAIR_ROUNDS
    max_card_repair_rounds: int = DEFAULT_MAX_CARD_REPAIR_ROUNDS
    event_sink: PipelineEventSink | None = None
    writer_lease_held: bool = False

    def __post_init__(self) -> None:
        for name in ("contract_path", "code_root", "memory_root", "out_dir", "config_path"):
            if not Path(getattr(self, name)).is_absolute():
                raise ValueError(f"PipelineConfig.{name} must be an absolute path")
        if not str(self.authorization_ref).strip():
            raise ValueError("PipelineConfig.authorization_ref must be non-empty")
        if self.max_repair_rounds < 0 or self.max_card_repair_rounds < 0:
            raise ValueError("PipelineConfig repair round caps must be non-negative")


def merge_strip_roots(client: Any, cfg: PipelineConfig) -> tuple[str, ...]:
    roots = getattr(client, "strip_roots", ()) or ()
    return tuple(
        dict.fromkeys((*roots, str(cfg.code_root), str(cfg.memory_root), str(cfg.out_dir)))
    )
