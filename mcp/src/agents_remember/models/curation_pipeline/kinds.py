"""The closed vocabularies of the curated pipeline: which backend serves a call and why a run stopped.

A value that crosses the wire is defined here and imported by whoever decides it, never the
other way round. The literals carry the whole vocabulary: a new backend kind or stop reason is
added in this file, and every consumer's exhaustive match fails loudly until it is handled.
"""

from __future__ import annotations

from typing import Literal

#: The two ways a curated call reaches a model: an ephemeral host seat, or one local HTTP server.
type BackendKind = Literal["host_seat", "openai_compatible"]

#: Why a pipeline run ended. ``completed`` is the only successful end; every other value names
#: the guard that stopped the run, so a receipt can report it without a second table.
type StopReason = Literal[
    "completed",
    "slice_overflow",
    "anchor_retry_exhausted",
    "llm_schema_invalid",
    "backend_error",
    "permission_refused",
    "stall_limit",
    "gate_failed",
    "unstructured_review_directives",
]
