"""Strict JSON extraction: json.loads, single outer fence via splitlines(), fail-closed."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

_WINDOW = 80


@dataclass(frozen=True, slots=True)
class JsonExtraction:
    """One reply's parse outcome: parsed value or exact line/col diagnostic."""

    valid: bool
    value: Any | None = None
    preparse_used: bool = False
    preparse_reason: str | None = None
    error_detail: str | None = None


def _unfenced(text: str) -> str | None:
    lines = text.splitlines()
    if len(lines) < 2 or lines[-1].strip() != "```":
        return None
    head = lines[0].strip()
    if not head.startswith("```") or head[3:].strip().lower() not in ("", "json"):
        return None
    return "\n".join(lines[1:-1]).strip()


def format_diagnostic(text: str, error: json.JSONDecodeError) -> str:
    """Format exact line, column, and ±80-char caret window for bounded re-ask."""
    pos = max(0, min(error.pos, len(text)))
    excerpt = f"{text[max(0, pos - _WINDOW) : pos]}<-- HERE{text[pos : pos + _WINDOW]}"
    return f"JSONDecodeError at line {error.lineno}, column {error.colno}: {error.msg}. Around the error: {excerpt!r}."


def extract_json(raw_text: str) -> JsonExtraction:
    """Parse strict JSON, else one outer markdown fence via splitlines(), else fail."""
    text = raw_text.strip()
    if not text:
        return JsonExtraction(valid=False, error_detail="Empty reply content (expected JSON).")
    try:
        return JsonExtraction(valid=True, value=json.loads(text))
    except json.JSONDecodeError as first_err:
        inner = _unfenced(text)
        if not inner:
            return JsonExtraction(valid=False, error_detail=format_diagnostic(text, first_err))
        try:
            return JsonExtraction(True, json.loads(inner), True, "strip_markdown_fence")
        except json.JSONDecodeError as inner_err:
            return JsonExtraction(valid=False, error_detail=format_diagnostic(inner, inner_err))
