"""The run-level records a curated pipeline keeps: alignment, downgrades, drops and the summary.

These are the durable observation shapes of a run. A dropped chunk and a downgraded quote are
recorded, never silently repaired: the summary counts them so a receipt can say what the run
gave up on, and a caller can decide whether the result is still usable.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from agents_remember.models.curation_pipeline.kinds import StopReason


@dataclass(frozen=True, slots=True)
class DeterministicAlignmentRecord:
    """How one chunk's source anchor was aligned without a model's help.

    ``strategy`` names the deterministic rule that found the span (for example an exact quote
    match); ``aligned`` is false when no rule found one, and the chunk then needs a model pass
    or a downgrade. ``source_span`` is the half-open character range in the source when known.
    """

    chunk_id: str
    strategy: str
    aligned: bool
    source_span: tuple[int, int] | None = None


@dataclass(frozen=True, slots=True)
class QuoteDowngradeRecord:
    """One requested verbatim quote that could not be kept and what replaced it.

    ``reason`` is the deterministic finding that forced the downgrade; ``replacement_text`` is
    the text the run published instead, and ``kept`` says whether any part of the quote
    survived verbatim.
    """

    chunk_id: str
    quote: str
    replacement_text: str
    reason: str
    kept: bool = False


@dataclass(frozen=True, slots=True)
class DroppedChunkError:
    """One chunk the run could not carry, and whether that ends the run.

    ``fatal`` marks a chunk whose loss invalidates the run's output; a non-fatal drop is
    counted in the summary and the run continues. ``detail`` names the failing rule or error.
    """

    chunk_id: str
    reason: str
    detail: str | None = None
    fatal: bool = False


@dataclass(frozen=True, slots=True)
class PipelineRunSummary:
    """What one pipeline run did, in the counts a receipt reports.

    ``stop_reason`` is the run's single end word. The counts are measured by the run itself;
    ``profile`` names the ``orchestration.curatorPipeline`` profile the run resolved, or ``None``
    when the run used no backend.
    """

    stop_reason: StopReason
    phases_completed: tuple[str, ...] = ()
    profile: str | None = None
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    elapsed_seconds: float = 0.0
    dropped_chunks: int = 0
    quote_downgrades: int = 0
    alignment_records: tuple[DeterministicAlignmentRecord, ...] = field(default_factory=tuple)
