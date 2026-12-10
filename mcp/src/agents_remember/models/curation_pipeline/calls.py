"""One curated model call: what is asked, and the whole observable answer.

``slice_key`` groups the retries of one independent slice, so a backend can keep one seat for
those retries and no longer. ``shared_prefix`` is the stable text a prefix-caching server
reuses across the calls of a run. The result carries the raw text beside the parsed value so a
failed parse is repairable from the record alone: the diagnostic names the line, the column
and the ±80 characters around the error the model must fix.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class LLMCallRequest:
    """One bounded model call, addressed to a slice of one pipeline phase."""

    phase: str
    call_id: str
    slice_key: str
    system_prompt: str
    user_prompt: str
    shared_prefix: str = ""
    max_tokens: int | None = None
    temperature: float = 0.0
    expect_json: bool = True
    max_json_retries: int = 2


@dataclass(frozen=True, slots=True)
class LLMCallResult:
    """What one call produced, including the parse outcome and the telemetry of the exchange.

    ``ok`` is true only when a reply arrived and, when the request expected JSON, a value was
    parsed from it. ``retries_used`` counts the repair exchanges after the first reply. Token
    counts are the backend's own reading of the reply, or ``None`` where the host does not
    surface them; they are never estimated and reported as measured.
    """

    ok: bool
    raw_text: str = ""
    parsed_json: Any | None = None
    json_valid: bool = False
    json_preparse_used: bool = False
    json_preparse_reason: str | None = None
    json_error_detail: str | None = None
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    elapsed_seconds: float = 0.0
    tool_calls_detected: bool = False
    error: str | None = None
    retries_used: int = 0
