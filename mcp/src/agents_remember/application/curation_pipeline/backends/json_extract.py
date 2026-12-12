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
_DIAGNOSTIC_WINDOW = 100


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


def _looks_like_json_opener(text: str, pos: int, opener: str) -> bool:
    if pos == len(text) - len(text.lstrip()):
        return True
    nxt = _next_significant(text, pos)
    if opener == "{":
        return nxt in ('"', "}")
    return nxt in ('"', "{", "[", "]", "-", "t", "f", "n") or nxt.isdigit()


def _skip_broken_container(text: str, start: int, opener: str, closer: str) -> int:
    """Advance past a failed container at ``start`` without entering its nested values."""
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        ch = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return index + 1
    return len(text) if _looks_like_json_opener(text, start, opener) else start + 1


def _scan_values(text: str, opener: str, closer: str) -> list[str]:
    """Scan top-level depth-0 JSON values starting with ``opener``, preferring the last one."""
    decoder = json.JSONDecoder()
    decoded: list[str] = []
    pos = text.find(opener)
    while pos != -1:
        try:
            _, end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            next_pos = _skip_broken_container(text, pos, opener, closer)
            pos = text.find(opener, next_pos)
            continue
        decoded.append(text[pos:end])
        pos = text.find(opener, end)
    return list(reversed(decoded))


def _prose_values(text: str) -> list[str]:
    """Scan top-level JSON values; never fall back from a broken ``[`` array to an inner ``{``."""
    stripped = text.lstrip()
    if stripped.startswith("["):
        return _scan_values(text, "[", "]")
    if stripped.startswith("{") or "{" in stripped:
        return _scan_values(text, "{", "}")
    return _scan_values(text, "[", "]")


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


def _iter_non_string_chars(text: str) -> list[tuple[str, int, int]]:
    """Return ``(char, line, col)`` for every character outside JSON string literals."""
    out: list[tuple[str, int, int]] = []
    in_string = False
    escaped = False
    line = col = 1
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        else:
            out.append((ch, line, col))
        if ch == "\n":
            line += 1
            col = 1
        else:
            col += 1
    return out


def _scan_bracket_balance(
    text: str,
) -> tuple[
    int, int, int, int, list[tuple[str, int, int]], tuple[str, int, int, str, int, int] | None
]:
    """Count ``{}``/``[]`` outside strings and track the first unclosed opener."""
    counts = {"{": 0, "}": 0, "[": 0, "]": 0}
    stack: list[tuple[str, int, int]] = []
    mismatch: tuple[str, int, int, str, int, int] | None = None
    for ch, line, col in _iter_non_string_chars(text):
        if ch not in counts:
            continue
        counts[ch] += 1
        if ch in ("{", "["):
            stack.append(("object" if ch == "{" else "array", line, col))
            continue
        want = "object" if ch == "}" else "array"
        if stack and stack[-1][0] == want:
            stack.pop()
        elif stack and mismatch is None:
            kind, ol, oc = stack[-1]
            mismatch = (kind, ol, oc, ch, line, col)
    return counts["{"], counts["}"], counts["["], counts["]"], stack, mismatch


def _bracket_stack_diagnostic(text: str) -> str:
    """Format explicit open/close counts and unclosed-container location (never auto-repairs)."""
    open_obj, close_obj, open_arr, close_arr, stack, mismatch = _scan_bracket_balance(text)
    notes: list[str] = []
    if open_obj != close_obj:
        diff = abs(open_obj - close_obj)
        state = f"{diff} object(s) unclosed" if open_obj > close_obj else f"{diff} extra '}}'"
        notes.append(f"you opened {open_obj} '{{' and closed {close_obj} '}}'; {state}")
    if open_arr != close_arr:
        diff = abs(open_arr - close_arr)
        state = f"{diff} array(s) unclosed" if open_arr > close_arr else f"{diff} extra ']'"
        notes.append(f"you opened {open_arr} '[' and closed {close_arr} ']'; {state}")
    if mismatch is not None:
        kind, ol, oc, ch, ml, mc = mismatch
        notes.append(
            f"the {kind} opened at line {ol} col {oc} is not closed before {ch!r} at line {ml} col {mc}"
        )
    elif stack:
        kind, ol, oc = stack[-1]
        notes.append(f"the {kind} opened at line {ol} col {oc} is not closed before end of reply")
    return " Bracket check: " + "; ".join(notes) + "." if notes else ""


def format_diagnostic(text: str, error: json.JSONDecodeError) -> str:
    """The exact ``JSONDecodeError`` finding, ±100-char (~200-char) caret window, and bracket stack."""
    position = max(0, min(error.pos, len(text)))
    before = text[max(0, position - _DIAGNOSTIC_WINDOW) : position]
    after = text[position : position + _DIAGNOSTIC_WINDOW]
    excerpt = f"{before}<-- HERE{after}"
    bracket_note = _bracket_stack_diagnostic(text)
    return (
        f"JSONDecodeError at line {error.lineno}, column {error.colno}: {error.msg}. "
        f"Around the error: {excerpt!r}.{bracket_note}"
    )
