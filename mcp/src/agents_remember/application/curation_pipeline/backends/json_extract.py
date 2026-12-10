"""Parse one JSON reply strictly first, then through logged, strictly benign pre-parses.

The strict parse is the whole answer on valid JSON: the text is handed to ``json.loads``
unmodified and nothing is rewritten, so a value that merely contains ``<think>`` inside a
string is never touched. Only when that fails do four benign repairs run, each reported in the
result: a thinking block around the value, a markdown code fence, prose around the outermost
value, and a trailing comma before a closing brace or bracket. Anything else stays invalid, and
the diagnostic names the exact line, column and ±80-character window so a ``:json_retry`` can
ask for that one fix.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

_LOGGER = logging.getLogger(__name__)
_THINK_BLOCK = re.compile(r"<think\b[^>]*>.*?</think\s*>", re.DOTALL | re.IGNORECASE)
_FENCED_JSON = re.compile(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", re.DOTALL | re.IGNORECASE)
_DIAGNOSTIC_WINDOW = 80


@dataclass(frozen=True, slots=True)
class JsonExtraction:
    """One reply's parse outcome: the value when valid, and exactly what the repairs did."""

    valid: bool
    value: Any | None = None
    preparse_used: bool = False
    preparse_reason: str | None = None
    error_detail: str | None = None


def extract_json(raw_text: str) -> JsonExtraction:
    """Parse one JSON value from a model reply, reporting every rewrite it needed."""
    text = raw_text.strip()
    if not text:
        return JsonExtraction(valid=False, error_detail="Empty reply content (expected JSON).")
    strict = _strict_value(text)
    if strict is not _INVALID:
        return JsonExtraction(valid=True, value=strict)
    for reason, candidate in _benign_candidates(text):
        if not candidate or candidate == text:
            continue
        value = _strict_value(candidate)
        if value is not _INVALID:
            _LOGGER.debug("benign JSON pre-parse taken: %s", reason)
            return JsonExtraction(
                valid=True, value=value, preparse_used=True, preparse_reason=reason
            )
    return JsonExtraction(valid=False, error_detail=_diagnostic(_diagnostic_target(text)))


_INVALID = object()


def _strict_value(text: str) -> Any:
    """``json.loads`` with a sentinel, so a valid ``null`` is not read as a failed parse."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return _INVALID


def _benign_candidates(text: str) -> list[tuple[str, str]]:
    """The repairs in order: a thinking block, fence, prose around the value, trailing commas."""
    candidates: list[tuple[str, str]] = []
    for base in _thinking_stripped(text):
        candidates.append(("strip_think_block", base))
        candidates.extend(("strip_think_block", value) for value in _prose_values(base))
    for fenced in _FENCED_JSON.findall(text):
        candidates.append(("strip_markdown_fence", fenced))
    unfenced = _strip_fence_lines(text)
    if unfenced != text:
        candidates.append(("strip_markdown_fence", unfenced))
        candidates.extend(("strip_surrounding_prose", value) for value in _prose_values(unfenced))
    candidates.extend(("strip_surrounding_prose", value) for value in _prose_values(text))
    for base in (unfenced, text):
        repaired = _strip_trailing_commas(base)
        if repaired != base:
            candidates.extend(("strip_trailing_comma", value) for value in _prose_values(repaired))
            candidates.append(("strip_trailing_comma", repaired))
    return candidates


def _thinking_stripped(text: str) -> list[str]:
    """The text without any thinking block, when the reply held one before its JSON."""
    stripped = _THINK_BLOCK.sub("", text).strip()
    if stripped == text.strip() or not stripped:
        return []
    _LOGGER.debug("reply carried a thinking block; stripping it before the benign parse")
    return [stripped]


def _strip_fence_lines(text: str) -> str:
    stripped = re.sub(r"^\s*```(?:json)?\s*\n?", "", text, flags=re.IGNORECASE)
    return re.sub(r"\n?\s*```\s*$", "", stripped).strip()


def _prose_values(text: str) -> list[str]:
    """The substrings that begin at the outermost value and end where it ends."""
    first = _outermost_start(text)
    if first == -1:
        return []
    values: list[str] = []
    try:
        _, end = json.JSONDecoder().raw_decode(text, first)
    except json.JSONDecodeError:
        end = -1
    if end != -1:
        values.append(text[first:end])
    closing = max(text.rfind("}"), text.rfind("]"))
    if closing > first:
        values.append(text[first : closing + 1])
    return values


def _outermost_start(text: str) -> int:
    starts = [index for index in (text.find("{"), text.find("[")) if index != -1]
    return min(starts) if starts else -1


def _strip_trailing_commas(text: str) -> str:
    """Remove commas that directly precede ``}`` or ``]`` outside a string literal."""
    out: list[str] = []
    in_string = False
    escaped = False
    index = 0
    while index < len(text):
        character = text[index]
        if in_string:
            out.append(character)
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            index += 1
            continue
        if character == '"':
            in_string = True
        elif character == "," and _next_significant(text, index) in "}]":
            index += 1
            continue
        out.append(character)
        index += 1
    return "".join(out)


def _next_significant(text: str, index: int) -> str:
    cursor = index + 1
    while cursor < len(text) and text[cursor] in " \t\r\n":
        cursor += 1
    return text[cursor] if cursor < len(text) else ""


def _diagnostic_target(text: str) -> str:
    first = _outermost_start(text)
    return text[first:] if first != -1 else text


def _diagnostic(target: str) -> str:
    try:
        json.loads(target)
    except json.JSONDecodeError as error:
        return format_diagnostic(target, error)
    return "The reply holds no JSON value to parse."


def format_diagnostic(text: str, error: json.JSONDecodeError) -> str:
    """The exact ``JSONDecodeError`` finding plus the ±80 characters that surround it."""
    position = max(0, min(error.pos, len(text)))
    before = text[max(0, position - _DIAGNOSTIC_WINDOW) : position]
    after = text[position : position + _DIAGNOSTIC_WINDOW]
    excerpt = f"{before}<-- HERE{after}"
    return (
        f"JSONDecodeError at line {error.lineno}, column {error.colno}: {error.msg}. "
        f"Around the error: {excerpt!r}"
    )
