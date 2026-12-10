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
    DEFAULT_MAX_TOKENS,
    DEFAULT_TIMEOUT_SECONDS,
)


@dataclass(frozen=True, slots=True)
class HostSeatProfileConfig:
    """A cloud model reached through the host's own subscription seat.

    ``reuse_session`` defaults to false: an independent slice gets a fresh seat, and a seat is
    reused only across the retries of one slice. ``harness_overhead_tokens`` is the room the
    harness's own system prompt and tool scaffolding occupy in the same context window, so the
    verbatim synthesis cap never hands the model more room than the window leaves.
    ``max_message_chars`` bounds one rendered message; a longer prompt travels as a scratch file.
    """

    harness: str
    model: str | None = None
    effort: str | None = None
    max_context: int | None = None
    reuse_session: bool = False
    harness_overhead_tokens: int = DEFAULT_HARNESS_OVERHEAD_TOKENS
    max_message_chars: int | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    kind: Literal["host_seat"] = "host_seat"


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
    max_tokens: int = DEFAULT_MAX_TOKENS
    api_key_env: str | None = None
    extra_body: Mapping[str, Any] = field(default_factory=dict)
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    kind: Literal["openai_compatible"] = "openai_compatible"


#: One named profile: the host-seat shape or the local-server shape, told apart by ``kind``.
type CuratorPipelineProfile = HostSeatProfileConfig | OpenAICompatProfileConfig


@dataclass(frozen=True, slots=True)
class CuratorPipelineSettings:
    """The parsed ``orchestration.curatorPipeline`` block: a default name and its profiles."""

    default_profile: str | None = None
    profiles: Mapping[str, CuratorPipelineProfile] = field(default_factory=dict)
