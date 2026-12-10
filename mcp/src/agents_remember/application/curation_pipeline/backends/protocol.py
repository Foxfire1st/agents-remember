"""What the curated pipeline asks of a model backend, and nothing about how one is served.

A backend answers one bounded JSON call, states the room a verbatim synthesis may use in the
model's context window, and releases every resource it owns. The protocol is the seam the
pipeline tests against: a fake backend is a callable answer, not a harness or an HTTP server.
"""

from __future__ import annotations

from types import TracebackType
from typing import Protocol, Self

from agents_remember.models.curation_pipeline import LLMCallRequest, LLMCallResult


class CurationModelBackend(Protocol):
    """One model backend of the curated pipeline, used as a context manager or closed by hand."""

    def complete_json(self, request: LLMCallRequest) -> LLMCallResult:
        """Answer one call; a failed exchange is a result with ``ok`` false, not an exception."""
        ...

    def verbatim_synth_cap(self, max_tokens: int) -> int:
        """The room a verbatim synthesis may take in this backend's context window, in tokens."""
        ...

    def close(self) -> None:
        """Release every resource this backend owns, including any live host seat."""
        ...

    def __enter__(self) -> Self: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...
