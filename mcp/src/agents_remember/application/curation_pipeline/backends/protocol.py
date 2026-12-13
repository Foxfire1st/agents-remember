"""What the curated pipeline asks of a model backend, and nothing about how one is served.

A backend answers one bounded JSON call, states its exact prompt budget in tokens, exposes its
configured output and batch bounds plus a sanitized profile fingerprint, and releases every
resource it owns. The protocol is the seam the pipeline tests against: a fake backend is a
callable answer, not a harness or an HTTP server.
"""

from __future__ import annotations

from types import TracebackType
from typing import Any, Protocol, Self

from agents_remember.models.curation_pipeline import LLMCallRequest, LLMCallResult


class CurationModelBackend(Protocol):
    """One model backend of the curated pipeline, used as a context manager or closed by hand."""

    @property
    def default_max_tokens(self) -> int:
        """The profile's default completion token limit when a request leaves max_tokens unset."""
        ...

    @property
    def max_items_per_batch(self) -> int:
        """The profile's maximum number of items packed into a single coarse batch call."""
        ...

    def complete_json(self, request: LLMCallRequest) -> LLMCallResult:
        """Answer one call; a failed exchange is a result with ``ok`` false, not an exception."""
        ...

    def prompt_budget(self, reserve_output_tokens: int | None = None) -> int:
        """Available input prompt tokens for one call, never capped by an arbitrary ceiling."""
        ...

    def profile_fingerprint(self) -> dict[str, Any]:
        """Sanitized, deterministic profile settings and SHA-256 digest for run provenance."""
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
