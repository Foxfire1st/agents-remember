"""The profile shapes ``orchestration.curatorPipeline`` resolves into.

A profile is validated settings, not a live backend: it names the harness or the HTTP server
and the bounds a call obeys. ``kind`` is the discriminator, and the two shapes stay separate so
a consumer cannot read a host-seat field off a local server profile by accident.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from agents_remember.kernel._agentic_settings_core import (
    DEFAULT_HARNESS_OVERHEAD_TOKENS,
    DEFAULT_MAX_ITEMS_PER_BATCH_HOST_SEAT,
    DEFAULT_MAX_ITEMS_PER_BATCH_OPENAI,
    DEFAULT_MAX_TOKENS,
    DEFAULT_SMALL_CONTEXT_MAX_TOKENS,
    DEFAULT_STRUCTURED_OUTPUT,
    DEFAULT_TIMEOUT_SECONDS,
    default_max_tokens_for_context,
)

#: Structured output capability modes supported on OpenAI-compatible profiles.
type StructuredOutputMode = Literal["json_schema", "json_object", "none"]


@dataclass(frozen=True, slots=True)
class HostSeatProfileConfig:
    """A cloud model reached through the host's own subscription seat.

    ``max_context`` is required and positive so prompt budgeting never falls back to a hidden
    floor. ``reuse_session`` defaults to true so one seat serves a leaf while staying below the
    proactive compaction margin. ``harness_overhead_tokens`` is the room the harness's own system
    prompt and tool scaffolding occupy in the same context window. ``max_message_chars`` bounds
    one rendered message; a longer prompt travels as a scratch file.
    """

    harness: str
    max_context: int
    model: str | None = None
    effort: str | None = None
    reuse_session: bool = True
    max_tokens: int | None = None
    harness_overhead_tokens: int = DEFAULT_HARNESS_OVERHEAD_TOKENS
    max_items_per_batch: int | None = None
    max_message_chars: int | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    kind: Literal["host_seat"] = "host_seat"

    @property
    def effective_max_tokens(self) -> int:
        if self.max_tokens is not None:
            return self.max_tokens
        return default_max_tokens_for_context(
            self.max_context, overhead_tokens=self.harness_overhead_tokens
        )

    @property
    def effective_max_items_per_batch(self) -> int:
        return (
            self.max_items_per_batch
            if self.max_items_per_batch is not None
            else DEFAULT_MAX_ITEMS_PER_BATCH_HOST_SEAT
        )


@dataclass(frozen=True, slots=True)
class OpenAICompatProfileConfig:
    """One local AI server that speaks the OpenAI chat-completions shape.

    ``api_key_env`` names the environment variable holding a key; it never holds the key. An
    absent name means the server takes no ``Authorization`` header at all. ``extra_body`` is the
    single pass-through object for server-specific request fields, merged into the payload
    without rewriting its keys.
    """

    base_url: str
    model: str
    max_context: int
    max_tokens: int | None = None
    max_items_per_batch: int | None = None
    api_key_env: str | None = None
    extra_body: Mapping[str, Any] = field(default_factory=dict)
    structured_output: StructuredOutputMode = DEFAULT_STRUCTURED_OUTPUT
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    kind: Literal["openai_compatible"] = "openai_compatible"

    @property
    def effective_max_tokens(self) -> int:
        if self.max_tokens is not None:
            return self.max_tokens
        return default_max_tokens_for_context(self.max_context, overhead_tokens=0)

    @property
    def effective_max_items_per_batch(self) -> int:
        return (
            self.max_items_per_batch
            if self.max_items_per_batch is not None
            else DEFAULT_MAX_ITEMS_PER_BATCH_OPENAI
        )


#: One named profile: the host-seat shape or the local-server shape, told apart by ``kind``.
type CuratorPipelineProfile = HostSeatProfileConfig | OpenAICompatProfileConfig


@dataclass(frozen=True, slots=True)
class CuratorPipelineSettings:
    """The parsed ``orchestration.curatorPipeline`` block: a default name and its profiles."""

    default_profile: str | None = None
    profiles: Mapping[str, CuratorPipelineProfile] = field(default_factory=dict)


__all__ = [
    "DEFAULT_HARNESS_OVERHEAD_TOKENS",
    "DEFAULT_MAX_ITEMS_PER_BATCH_HOST_SEAT",
    "DEFAULT_MAX_ITEMS_PER_BATCH_OPENAI",
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_SMALL_CONTEXT_MAX_TOKENS",
    "DEFAULT_STRUCTURED_OUTPUT",
    "DEFAULT_TIMEOUT_SECONDS",
    "CuratorPipelineProfile",
    "CuratorPipelineSettings",
    "HostSeatProfileConfig",
    "OpenAICompatProfileConfig",
    "StructuredOutputMode",
    "default_max_tokens_for_context",
]
