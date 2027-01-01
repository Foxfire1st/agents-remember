"""Dual-bound coarse batching, 1:1 per-item validation, quote grounding, and bounded re-ask.

Packs worklist items under three simultaneous bounds:
1. Input prompt budget (``backend.prompt_budget()`` — never silently truncates; fails closed as
   ``StopReason.SLICE_OVERFLOW`` if a single item overflows).
2. Output token budget (``<= 45% * backend.default_max_tokens`` using concrete per-item estimates).
3. Profile-tunable item count cap (``backend.max_items_per_batch``).

Every batch reply is validated 1:1 against expected item IDs and an optional semantic validator
(such as substring-exact quote grounding). Missing or invalid items trigger a bounded single-item
re-ask before failing closed.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Final, NoReturn

from agents_remember.application.curation_pipeline.backends.protocol import CurationModelBackend
from agents_remember.application.curation_pipeline.backends.token_gate import (
    count_tokens,
    sanitize_profile_fingerprint,
)
from agents_remember.models.curation_pipeline import LLMCallRequest, stage_response_schema

from .config import HarnessAbort, PipelineEventSink, StopReason, emit_pipeline_event
from .prompts import sanitize_prompt_text
from .stage1.renderer import HeadingSection

#: Per-item output-token estimates governing the 45% output-budget rail.
OUTPUT_TOKENS_INVARIANT: Final[int] = 1_200
OUTPUT_TOKENS_TRIAGE: Final[int] = 350
OUTPUT_TOKENS_CARD: Final[int] = 800
OUTPUT_TOKENS_FAMILY: Final[int] = 800
OUTPUT_TOKENS_DEPENDENT: Final[int] = 800
OUTPUT_TOKENS_GENERIC: Final[int] = 800
OUTPUT_TOKENS_COHERENCE: Final[int] = 400
OUTPUT_TOKENS_CARD_ANCHOR: Final[int] = 150
OUTPUT_TOKENS_REF_HUNK: Final[int] = 300
MAX_STALE_REFS_PER_CHUNK: Final[int] = 24
OUTPUT_BUDGET_FRACTION: Final[float] = 0.45
_MAX_ITEM_REASKS: Final[int] = 1
_HEX_LOWER: Final[frozenset[str]] = frozenset("0123456789abcdef")


@dataclass(frozen=True, slots=True)
class CallRecord:
    """One logged model call with prompt hash, tokens, timing, and parsed JSON payload."""

    call_id: str
    phase: str
    slice_label: str
    prompt_sha256: str
    parsed_json: dict[str, Any]
    raw_text: str = ""
    reasoning_text: str = ""
    reasoning_chars: int = 0
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    elapsed_seconds: float = 0.0
    retries_used: int = 0
    shared_prefix_used: bool = False
    ok: bool = True
    error: str | None = None
    brief_chars: int = 0

    def to_document(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "callId": self.call_id,
            "phase": self.phase,
            "sliceLabel": self.slice_label,
            "promptSha256": self.prompt_sha256,
            "ok": self.ok,
            "promptTokens": self.prompt_tokens,
            "completionTokens": self.completion_tokens,
            "cachedTokens": self.cached_tokens,
            "elapsedSeconds": round(self.elapsed_seconds, 3),
            "retriesUsed": self.retries_used,
            "sharedPrefixUsed": self.shared_prefix_used,
        }
        if self.error is not None:
            doc["error"] = self.error
        if self.reasoning_chars:
            doc["reasoningChars"] = self.reasoning_chars
        if self.brief_chars:
            doc["briefChars"] = self.brief_chars
        return doc

    def to_dict(self) -> dict[str, Any]:
        return self.to_document()


@dataclass(frozen=True, slots=True)
class DualBoundSpec:
    """Simultaneous input-token, output-token, and item-count limits for one batch pack."""

    prompt_budget: int
    overhead_tokens: int
    max_output_tokens: int
    est_output_per_item: int
    max_items_per_batch: int
    label: str


@dataclass
class BatchRunTelemetry:
    """Counters tracked across one pipeline run's model calls."""

    item_reasks: int = 0
    slice_overflows: int = 0
    batch_halvings: int = 0
    reasoning_exhaustions: int = 0
    quote_downgrades: int = 0
    unexplained_attach_downgrades: int = 0


def max_items_by_output_budget(max_output_tokens: int, est_output_per_item: int) -> int:
    """Maximum items whose estimated output stays within 45% of ``max_output_tokens``."""
    output_cap = int(max_output_tokens * OUTPUT_BUDGET_FRACTION)
    return max(1, output_cap // max(1, est_output_per_item))


def pack_batches[T](
    items: Sequence[T],
    *,
    render_item: Callable[[T], str],
    spec: DualBoundSpec,
) -> list[list[T]]:
    """Pack items into coarse batches respecting input, output, and item-count bounds."""
    if not items:
        return []
    input_room = spec.prompt_budget - spec.overhead_tokens
    if input_room <= 0:
        raise HarnessAbort(
            StopReason.SLICE_OVERFLOW,
            f"{spec.label}: overhead_tokens ({spec.overhead_tokens}) leaves no room in "
            f"prompt_budget ({spec.prompt_budget})",
            overflow_kind="prompt_budget",
        )
    count_cap = min(
        max(1, spec.max_items_per_batch),
        max_items_by_output_budget(spec.max_output_tokens, spec.est_output_per_item),
    )
    batches: list[list[T]] = []
    current: list[T] = []
    current_tokens = 0
    for item in items:
        item_tokens = count_tokens(render_item(item))
        if item_tokens > input_room:
            raise HarnessAbort(
                StopReason.SLICE_OVERFLOW,
                f"{spec.label}: single item requires {item_tokens} tokens, exceeding available "
                f"prompt_budget room {input_room} (prompt_budget={spec.prompt_budget}, "
                f"overhead={spec.overhead_tokens})",
                overflow_kind="prompt_budget",
            )
        if current and (len(current) >= count_cap or current_tokens + item_tokens > input_room):
            batches.append(current)
            current = [item]
            current_tokens = item_tokens
        else:
            current.append(item)
            current_tokens += item_tokens
    if current:
        batches.append(current)
    return batches


def needs_heading_range_batching(anchor_count: int, max_output_tokens: int) -> bool:
    """True when one card's dirty/stale anchors exceed the computed chunk or output cap."""
    return anchor_count > max_stale_refs_per_chunk(
        max_output_tokens
    ) or anchor_count * OUTPUT_TOKENS_CARD_ANCHOR > int(max_output_tokens * OUTPUT_BUDGET_FRACTION)


def pack_heading_ranges(
    sections: Sequence[HeadingSection],
    *,
    max_output_tokens: int,
) -> list[list[HeadingSection]]:
    """Partition contiguous ``##`` heading sections by output budget (150 tok/anchor)."""
    if not sections:
        return []
    output_cap = max(OUTPUT_TOKENS_CARD_ANCHOR, int(max_output_tokens * OUTPUT_BUDGET_FRACTION))
    groups: list[list[HeadingSection]] = []
    current: list[HeadingSection] = []
    current_est = 0
    for section in sections:
        section_est = max(1, len(section.marker_numbers)) * OUTPUT_TOKENS_CARD_ANCHOR
        if current and current_est + section_est > output_cap:
            groups.append(current)
            current = [section]
            current_est = section_est
        else:
            current.append(section)
            current_est += section_est
    if current:
        groups.append(current)
    return groups


def _ref_sort_key(ref: str) -> tuple[int, int, str]:
    s = ref.strip()
    return (0, int(s), s) if s.isdigit() else (1, 0, s)


def max_stale_refs_per_chunk(max_output_tokens: int) -> int:
    """Output-bounded cap on stale reference hunks per single large-card call (<= 24)."""
    budget_cap = int(max_output_tokens * OUTPUT_BUDGET_FRACTION) // OUTPUT_TOKENS_REF_HUNK
    return max(1, min(MAX_STALE_REFS_PER_CHUNK, budget_cap))


def chunk_stale_refs(ref_nums: Sequence[str], *, max_output_tokens: int) -> list[list[str]]:
    """Split stale reference numbers into deterministic disjoint chunks within output budget."""
    ordered = sorted({str(r).strip() for r in ref_nums if str(r).strip()}, key=_ref_sort_key)
    if not ordered:
        return []
    cap = max_stale_refs_per_chunk(max_output_tokens)
    return [ordered[i : i + cap] for i in range(0, len(ordered), cap)]


def _is_hex_hash(text: str, *, min_len: int = 7) -> bool:
    return len(text) >= min_len and all(ch in _HEX_LOWER for ch in text)


def _is_hunk_span(token: str, sign: str) -> bool:
    if not token.startswith(sign):
        return False
    body = token[1:]
    if "," in body:
        start, sep, count = body.partition(",")
        return bool(sep and start.isdigit() and count.isdigit())
    return body.isdigit()


def _is_hunk_header(line: str) -> bool:
    if not line.startswith("@@ -"):
        return False
    end = line.find(" @@", 4)
    if end == -1:
        return False
    parts = line[3:end].split(" ")
    return len(parts) == 2 and _is_hunk_span(parts[0], "-") and _is_hunk_span(parts[1], "+")


def _is_git_diff_header(line: str) -> bool:
    if not line.startswith("diff --git "):
        return False
    rest = line[11:]
    if not rest or rest[0].isspace():
        return False
    return len(rest.split()) >= 2


def _is_index_header(line: str) -> bool:
    if not line.startswith("index "):
        return False
    parts = line[6:].split(" ")
    if len(parts) not in (1, 2):
        return False
    if len(parts) == 2 and not parts[1].isdigit():
        return False
    left, sep, right = parts[0].partition("..")
    return bool(sep and _is_hex_hash(left) and _is_hex_hash(right))


def _is_meta_diff_header(line: str) -> bool:
    for prefix in ("new file mode ", "deleted file mode ", "old mode ", "new mode "):
        if line.startswith(prefix):
            return line[len(prefix) :].isdigit()
    for prefix in ("similarity index ", "dissimilarity index "):
        if line.startswith(prefix) and line.endswith("%"):
            return line[len(prefix) : -1].isdigit()
    for prefix in ("rename from ", "rename to ", "copy from ", "copy to "):
        if line.startswith(prefix):
            return len(line) > len(prefix)
    return False


def _is_diff_header(line: str) -> bool:
    """Match only genuine git unified-diff headers via line prefixes, never code lines."""
    if line.startswith(("--- a/", "--- /dev/null", "+++ b/", "+++ /dev/null")):
        return True
    if line == r"\ No newline at end of file":
        return True
    return (
        _is_git_diff_header(line)
        or _is_index_header(line)
        or _is_hunk_header(line)
        or _is_meta_diff_header(line)
    )


def _is_hunk_boundary(line: str) -> bool:
    return line.startswith("diff --git ") or _is_hunk_header(line)


def normalize_quote_line(line: str, *, is_diff_body: bool = False) -> str:
    """Strip at most one unified-diff marker (``+``/``-``/`` ``) and surrounding spaces."""
    raw = line.rstrip()
    if is_diff_body:
        if raw[:1] in ("+", "-", " "):
            raw = raw[1:]
    elif raw[:1] in ("+", "-") and not raw.startswith(("+++", "---")):
        raw = raw[1:]
    return raw.strip()


def _count_tokens(text: str) -> int:
    count = 0
    in_word = False
    for ch in text:
        word_ch = ch.isalnum() or ch == "_"
        if word_ch and not in_word:
            count += 1
        in_word = word_ch
    return count


def _diff_segments(diff_text: str) -> list[list[str]]:
    """Split one file's unified diff into hunk-bounded runs of normalized body lines."""
    segments: list[list[str]] = []
    current: list[str] = []
    for line in diff_text.splitlines():
        if _is_hunk_boundary(line):
            if current:
                segments.append(current)
                current = []
            continue
        if _is_diff_header(line):
            continue
        current.append(normalize_quote_line(line, is_diff_body=True))
    if current:
        segments.append(current)
    return segments


def _trim_blank_edges(lines: list[str]) -> list[str]:
    start, end = 0, len(lines)
    while start < end and not lines[start]:
        start += 1
    while end > start and not lines[end - 1]:
        end -= 1
    return lines[start:end]


def _matches_one_file_diff(quote_lines: list[str], diff_text: str) -> bool:
    k = len(quote_lines)
    for seg in _diff_segments(diff_text):
        for i in range(0, len(seg) - k + 1):
            if seg[i : i + k] == quote_lines:
                return True
    return False


def _line_has_token_phrase(quote_line: str, corpus_line: str) -> bool:
    if quote_line == corpus_line:
        return True
    q_norm = " ".join(quote_line.split())
    if not q_norm:
        return False
    c_norm = " ".join(corpus_line.split())
    need_left = q_norm[0].isalnum() or q_norm[0] == "_"
    need_right = q_norm[-1].isalnum() or q_norm[-1] == "_"
    idx = c_norm.find(q_norm)
    while idx != -1:
        end = idx + len(q_norm)
        left_ok = (
            not need_left or idx == 0 or not (c_norm[idx - 1].isalnum() or c_norm[idx - 1] == "_")
        )
        right_ok = (
            not need_right
            or end == len(c_norm)
            or not (c_norm[end].isalnum() or c_norm[end] == "_")
        )
        if left_ok and right_ok:
            return True
        idx = c_norm.find(q_norm, idx + 1)
    return False


def _matches_record_corpus(quote_lines: list[str], corpus: str | Mapping[str, str]) -> bool:
    text = "\n".join(corpus.values()) if isinstance(corpus, Mapping) else corpus
    corpus_lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(quote_lines) == 1:
        return any(_line_has_token_phrase(quote_lines[0], cl) for cl in corpus_lines)
    q_nonempty = [ln for ln in quote_lines if ln]
    k = len(q_nonempty)
    return any(corpus_lines[i : i + k] == q_nonempty for i in range(0, len(corpus_lines) - k + 1))


def validate_quote_grounding(
    quote: str,
    corpus: str | Mapping[str, str],
    *,
    is_diff: bool = True,
    min_tokens: int = 2,
) -> bool:
    """Verify ``quote`` against per-file diff lines or record prose lines.

    For diffs (``is_diff=True``): checks each file diff independently (never across files or
    across ``@@`` hunks), excludes only genuine unified-diff headers, normalizes per line
    (stripping the diff marker and outer whitespace), requires ``quote`` to equal one line or
    a contiguous run of consecutive lines, and requires at least ``min_tokens`` word tokens.
    For record corpora (``is_diff=False``): requires at least ``min_tokens`` word tokens and
    matches either a token-bounded phrase inside one line or consecutive lines in the record.
    """
    raw = quote.strip()
    if not raw or not corpus:
        return False
    raw_lines = raw.splitlines()
    if is_diff and any(_is_diff_header(line) for line in raw_lines):
        return False
    quote_lines = _trim_blank_edges(
        [normalize_quote_line(line, is_diff_body=False) for line in raw_lines]
    )
    if not quote_lines or _count_tokens(" ".join(quote_lines)) < min_tokens:
        return False
    if is_diff:
        diffs = list(corpus.values()) if isinstance(corpus, Mapping) else [corpus]
        return any(d and _matches_one_file_diff(quote_lines, d) for d in diffs)
    return _matches_record_corpus(quote_lines, corpus)


def _build_call_record(
    request: LLMCallRequest,
    slice_label: str,
    prompt_sha: str,
    result: Any,
    *,
    error: str | None = None,
) -> CallRecord:
    raw_parsed = result.parsed_json if error is None else None
    parsed = raw_parsed if isinstance(raw_parsed, dict) else {}
    authored = parsed.get("reasoning") if error is None else None
    reasoning_text = authored if isinstance(authored, str) else ""
    reasoning_chars = int(getattr(result, "reasoning_chars", 0) or 0)
    return CallRecord(
        call_id=request.call_id,
        phase=request.phase,
        slice_label=slice_label,
        prompt_sha256=prompt_sha,
        parsed_json=parsed,
        raw_text=str(getattr(result, "raw_text", "") or ""),
        reasoning_text=reasoning_text,
        reasoning_chars=reasoning_chars,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        cached_tokens=result.cached_tokens,
        elapsed_seconds=result.elapsed_seconds,
        retries_used=result.retries_used,
        shared_prefix_used=bool(request.shared_prefix),
        ok=error is None,
        error=error,
    )


@dataclass
class BatchModelClient:
    """Thin logged wrapper over ``CurationModelBackend`` with fail-closed budget enforcement."""

    backend: CurationModelBackend
    system_prompt: str
    shared_prefix: str = ""
    strip_roots: tuple[str, ...] = ()
    call_id_prefix: str = ""
    event_sink: PipelineEventSink | None = None
    calls: list[CallRecord] = field(default_factory=list)
    telemetry: BatchRunTelemetry = field(default_factory=BatchRunTelemetry)
    _call_seq: int = field(default=0, init=False, repr=False)
    _active_brief_chars: int = field(default=0, init=False, repr=False)

    @contextmanager
    def brief_chars_scope(self, brief_chars: int) -> Generator[None]:
        prev = self._active_brief_chars
        self._active_brief_chars = max(0, brief_chars)
        try:
            yield
        finally:
            self._active_brief_chars = prev

    @property
    def prompt_budget(self) -> int:
        return self.backend.prompt_budget()

    @property
    def default_max_tokens(self) -> int:
        return self.backend.default_max_tokens

    @property
    def max_items_per_batch(self) -> int:
        return self.backend.max_items_per_batch

    def _next_call_id(self) -> str:
        self._call_seq = max(self._call_seq, len(self.calls)) + 1
        return f"{self.call_id_prefix}call-{self._call_seq:04d}"

    def _check_prompt_budget(
        self, phase: str, slice_label: str, prefix: str, user_prompt: str
    ) -> tuple[int, int]:
        budget = self.backend.prompt_budget()
        sys_tok = count_tokens(self.system_prompt)
        prefix_tok = count_tokens(prefix)
        user_tok = count_tokens(user_prompt)
        total = sys_tok + prefix_tok + user_tok
        if total > budget:
            self.telemetry.slice_overflows += 1
            safe_fp = sanitize_profile_fingerprint(self.backend.profile_fingerprint())
            profile_summary = json.dumps(safe_fp, sort_keys=True, separators=(",", ":"))
            raise HarnessAbort(
                StopReason.SLICE_OVERFLOW,
                f"{phase}:{slice_label}: prompt tokens {total} exceed "
                f"prompt_budget {budget} (system={sys_tok}, shared_prefix={prefix_tok}, "
                f"user={user_tok}, profile={profile_summary})",
                overflow_kind="prompt_budget",
            )
        return total, budget

    def _abort_failed_result(self, phase: str, slice_label: str, result: Any) -> NoReturn:
        err = result.error or "backend_error"
        if err == "permission_refused" or result.tool_calls_detected:
            raise HarnessAbort(StopReason.PERMISSION_REFUSED, f"{phase}:{slice_label}: {err}")
        if err == "reasoning_exhausted_tokens":
            self.telemetry.reasoning_exhaustions += 1
            self.telemetry.slice_overflows += 1
            finish_reason = getattr(result, "finish_reason", None)
            reasoning_chars = getattr(result, "reasoning_chars", 0)
            raise HarnessAbort(
                StopReason.SLICE_OVERFLOW,
                f"{phase}:{slice_label}: reasoning_exhausted_tokens "
                f"(finish_reason={finish_reason}, reasoning_chars={reasoning_chars})",
                overflow_kind="reasoning_exhausted",
            )
        if err == "prompt_budget_exceeded" or err.startswith("slice_overflow"):
            self.telemetry.slice_overflows += 1
            raise HarnessAbort(
                StopReason.SLICE_OVERFLOW,
                f"{phase}:{slice_label}: {err}",
                overflow_kind="prompt_budget",
            )
        if getattr(result, "finish_reason", None) == "length":
            self.telemetry.slice_overflows += 1
            raise HarnessAbort(
                StopReason.SLICE_OVERFLOW,
                f"{phase}:{slice_label}: output truncated (finish_reason=length, error={err})",
                overflow_kind="length",
            )
        if err == "json_invalid":
            raise HarnessAbort(
                StopReason.LLM_SCHEMA_INVALID,
                f"{phase}:{slice_label}: invalid JSON ({result.json_error_detail})",
            )
        raise HarnessAbort(StopReason.BACKEND_ERROR, f"{phase}:{slice_label}: {err}")

    def _emit_call_completed(
        self,
        request: LLMCallRequest,
        slice_label: str,
        result: Any,
        *,
        error: str | None = None,
    ) -> None:
        fields: dict[str, Any] = {
            "callId": request.call_id,
            "phase": request.phase,
            "sliceLabel": slice_label,
            "ok": error is None,
            "elapsedSeconds": round(result.elapsed_seconds, 3),
            "retriesUsed": result.retries_used,
        }
        if self._active_brief_chars:
            fields["briefChars"] = self._active_brief_chars
        if error is None:
            fields.update(
                promptTokens=result.prompt_tokens,
                completionTokens=result.completion_tokens,
                cachedTokens=result.cached_tokens,
            )
        else:
            fields["error"] = error
        emit_pipeline_event(self.event_sink, "call_completed", **fields)

    def _record_and_unwrap(
        self,
        request: LLMCallRequest,
        slice_label: str,
        prompt_sha: str,
        result: Any,
    ) -> CallRecord:
        bc = self._active_brief_chars
        if not result.ok:
            error = str(result.error or "backend_error")
            rec = _build_call_record(request, slice_label, prompt_sha, result, error=error)
            self.calls.append(replace(rec, brief_chars=bc) if bc else rec)
            self._emit_call_completed(request, slice_label, result, error=error)
            self._abort_failed_result(request.phase, slice_label, result)
        parsed = result.parsed_json
        if not isinstance(parsed, dict):
            error = f"expected_json_object:{type(parsed).__name__}"
            rec = _build_call_record(request, slice_label, prompt_sha, result, error=error)
            self.calls.append(replace(rec, brief_chars=bc) if bc else rec)
            self._emit_call_completed(request, slice_label, result, error=error)
            raise HarnessAbort(
                StopReason.LLM_SCHEMA_INVALID,
                f"{request.phase}:{slice_label}: expected top-level JSON object, "
                f"got {type(parsed).__name__}",
            )
        rec = _build_call_record(request, slice_label, prompt_sha, result)
        record = replace(rec, brief_chars=bc) if bc else rec
        self.calls.append(record)
        self._emit_call_completed(request, slice_label, result)
        return record

    def call_json(
        self,
        *,
        phase: str,
        slice_label: str,
        user_prompt: str,
        use_shared_prefix: bool = True,
        response_schema: dict[str, Any] | None = None,
    ) -> CallRecord:
        """Execute one JSON call through the backend, checking budget fail-closed first."""
        prefix = self.shared_prefix if use_shared_prefix else ""
        total_tok, budget = self._check_prompt_budget(phase, slice_label, prefix, user_prompt)
        call_id = self._next_call_id()
        prompt_sha = hashlib.sha256(
            f"{self.system_prompt}\n---\n{prefix}\n---\n{user_prompt}".encode()
        ).hexdigest()
        request = LLMCallRequest(
            phase=phase,
            call_id=call_id,
            slice_key=f"{phase}:{slice_label}",
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            shared_prefix=prefix,
            max_tokens=None,
            temperature=0.0,
            expect_json=True,
            max_json_retries=2,
            response_schema=(
                response_schema if response_schema is not None else stage_response_schema(phase)
            ),
        )
        emit_pipeline_event(
            self.event_sink,
            "call_started",
            callId=call_id,
            phase=phase,
            sliceLabel=slice_label,
            promptTokens=total_tok,
            budget=budget,
        )
        result = self.backend.complete_json(request)
        return self._record_and_unwrap(request, slice_label, prompt_sha, result)

    def close(self) -> None:
        self.backend.close()


@dataclass(frozen=True, slots=True)
class BatchExecutionConfig:
    """Parameters governing one dual-bound batched stage execution."""

    phase: str
    build_prompt: Callable[[Sequence[dict[str, Any]]], str]
    est_output_per_item: int
    validate_item: Callable[[dict[str, Any], dict[str, Any]], str | None] | None = None
    use_shared_prefix: bool = True
    build_prompt_without_shared: Callable[[Sequence[dict[str, Any]]], str] | None = None
    accept_reask_validator: Callable[[dict[str, Any], dict[str, Any]], str | None] | None = None
    response_schema: dict[str, Any] | None = None
    id_keys: tuple[str, ...] = ("id",)
    brief_chars: int = 0


def _pack_with_fallback(
    client: BatchModelClient,
    items: Sequence[dict[str, Any]],
    config: BatchExecutionConfig,
) -> tuple[list[list[dict[str, Any]]], Callable[[Sequence[dict[str, Any]]], str], bool]:
    use_shared = bool(config.use_shared_prefix and client.shared_prefix)
    prompt_fn = config.build_prompt
    sys_tok = count_tokens(client.system_prompt)
    prefix_tok = count_tokens(client.shared_prefix) if use_shared else 0
    item_cap = max(1, client.max_items_per_batch)
    try:
        batches = pack_batches(
            items,
            render_item=lambda it: prompt_fn([it]),
            spec=DualBoundSpec(
                prompt_budget=client.prompt_budget,
                overhead_tokens=sys_tok + prefix_tok + 1_024,
                max_output_tokens=client.default_max_tokens,
                est_output_per_item=config.est_output_per_item,
                max_items_per_batch=item_cap,
                label=config.phase,
            ),
        )
        return batches, prompt_fn, use_shared
    except HarnessAbort as abort:
        if abort.stop_reason is not StopReason.SLICE_OVERFLOW or not use_shared:
            raise
    fallback_fn = config.build_prompt_without_shared or config.build_prompt
    batches = pack_batches(
        items,
        render_item=lambda it: fallback_fn([it]),
        spec=DualBoundSpec(
            prompt_budget=client.prompt_budget,
            overhead_tokens=sys_tok + 1_024,
            max_output_tokens=client.default_max_tokens,
            est_output_per_item=config.est_output_per_item,
            max_items_per_batch=item_cap,
            label=f"{config.phase}_no_prefix",
        ),
    )
    return batches, fallback_fn, False


def run_halving_batches[T, R](
    items: Sequence[T],
    run_slice: Callable[[list[T], str], R],
    *,
    telemetry: BatchRunTelemetry,
    label_prefix: str = "batch",
    on_halve: Callable[[str, int, HarnessAbort], None] | None = None,
) -> list[R]:
    """Run ``run_slice`` over ``items``, recursively halving on typed slice overflow."""
    slice_items = list(items)
    if not slice_items:
        return []
    try:
        return [run_slice(slice_items, label_prefix)]
    except HarnessAbort as abort:
        if (
            abort.stop_reason is StopReason.SLICE_OVERFLOW
            and abort.overflow_kind is not None
            and len(slice_items) > 1
        ):
            telemetry.batch_halvings += 1
            if on_halve is not None:
                on_halve(label_prefix, len(slice_items), abort)
            mid = len(slice_items) // 2
            left = run_halving_batches(
                slice_items[:mid],
                run_slice,
                telemetry=telemetry,
                label_prefix=f"{label_prefix}_a",
                on_halve=on_halve,
            )
            right = run_halving_batches(
                slice_items[mid:],
                run_slice,
                telemetry=telemetry,
                label_prefix=f"{label_prefix}_b",
                on_halve=on_halve,
            )
            return [*left, *right]
        raise


def _run_batched_slice(
    client: BatchModelClient,
    batch: list[dict[str, Any]],
    active_cfg: BatchExecutionConfig,
    slice_label: str,
    reasks_used: dict[str, int],
) -> list[tuple[dict[str, Any], dict[str, Any], CallRecord]]:
    try:
        call = client.call_json(
            phase=active_cfg.phase,
            slice_label=slice_label,
            user_prompt=active_cfg.build_prompt(batch),
            use_shared_prefix=active_cfg.use_shared_prefix,
            response_schema=active_cfg.response_schema,
        )
    except HarnessAbort as abort:
        if (
            len(batch) == 1
            and abort.stop_reason is StopReason.SLICE_OVERFLOW
            and abort.overflow_kind == "reasoning_exhausted"
        ):
            item_id = str(batch[0]["id"])
            if reasks_used.get(item_id, 0) < _MAX_ITEM_REASKS:
                return _retry_single_reasoning_exhausted(
                    client, batch[0], active_cfg, slice_label, reasks_used
                )
        raise
    return _resolve_batch_reply(client, batch, call, active_cfg, reasks_used)


def _retry_single_reasoning_exhausted(
    client: BatchModelClient,
    item: dict[str, Any],
    active_cfg: BatchExecutionConfig,
    slice_label: str,
    reasks_used: dict[str, int],
) -> list[tuple[dict[str, Any], dict[str, Any], CallRecord]]:
    item_id = str(item["id"])
    reasks_used[item_id] = reasks_used.get(item_id, 0) + 1
    client.telemetry.item_reasks += 1
    prompt = (
        f"{active_cfg.build_prompt([item])}\n"
        "RETRY AFTER REASONING TOKEN EXHAUSTION: Keep reasoning brief and emit the complete "
        "JSON object directly.\n"
    )
    try:
        call = client.call_json(
            phase=f"{active_cfg.phase}_retry",
            slice_label=f"{slice_label}_retry",
            user_prompt=prompt,
            use_shared_prefix=active_cfg.use_shared_prefix,
            response_schema=active_cfg.response_schema,
        )
    except HarnessAbort as abort:
        if abort.stop_reason is StopReason.SLICE_OVERFLOW and abort.overflow_kind is not None:
            raise HarnessAbort(
                StopReason.SLICE_OVERFLOW,
                f"{active_cfg.phase}: single-item retry exhausted budget for {item_id!r}: "
                f"{abort.detail}",
                overflow_kind=None,
            ) from abort
        raise
    return _resolve_batch_reply(client, [item], call, active_cfg, reasks_used)


def _resolve_batch_reply(
    client: BatchModelClient,
    batch: Sequence[dict[str, Any]],
    call: CallRecord,
    active_cfg: BatchExecutionConfig,
    reasks_used: dict[str, int],
) -> list[tuple[dict[str, Any], dict[str, Any], CallRecord]]:
    by_id, dups = _index_reply_items(call.parsed_json, id_keys=active_cfg.id_keys)
    resolved: list[tuple[dict[str, Any], dict[str, Any], CallRecord]] = []
    for item in batch:
        item_id = str(item["id"])
        answer = None if item_id in dups else by_id.get(item_id)
        dup_err = f"batch reply contained duplicate entries for item id {item_id!r}"
        if reasks_used.get(item_id, 0) >= _MAX_ITEM_REASKS:
            final_validator = (
                active_cfg.accept_reask_validator
                if active_cfg.accept_reask_validator is not None
                else active_cfg.validate_item
            )
            err = dup_err if item_id in dups else _check_item(item, answer, final_validator)
            if err is not None or answer is None:
                raise HarnessAbort(
                    StopReason.LLM_SCHEMA_INVALID,
                    f"{active_cfg.phase}: single-item retry budget exhausted for {item_id!r}: {err}",
                )
            resolved.append((item, answer, call))
            continue
        err = dup_err if item_id in dups else _check_item(item, answer, active_cfg.validate_item)
        if err is None and answer is not None:
            resolved.append((item, answer, call))
            continue
        reasks_used[item_id] = reasks_used.get(item_id, 0) + 1
        reask_answer, reask_call = _reask_single_item(
            client,
            item,
            active_cfg,
            err or f"omitted id {item_id!r}",
        )
        resolved.append((item, reask_answer, reask_call))
    return resolved


def execute_batched_items(
    client: BatchModelClient,
    items: Sequence[dict[str, Any]],
    config: BatchExecutionConfig,
) -> list[tuple[dict[str, Any], dict[str, Any], CallRecord]]:
    """Pack items under dual bounds, halve recursively on overflow, and validate 1:1 IDs."""
    if not items:
        return []
    batches, prompt_fn, use_shared = _pack_with_fallback(client, items, config)
    active_cfg = BatchExecutionConfig(
        phase=config.phase,
        build_prompt=prompt_fn,
        est_output_per_item=config.est_output_per_item,
        validate_item=config.validate_item,
        use_shared_prefix=use_shared,
        accept_reask_validator=config.accept_reask_validator,
        response_schema=config.response_schema,
        id_keys=config.id_keys,
        brief_chars=config.brief_chars,
    )
    reasks_used: dict[str, int] = {}
    resolved: list[tuple[dict[str, Any], dict[str, Any], CallRecord]] = []

    def _on_halve(label: str, size: int, abort: HarnessAbort) -> None:
        emit_pipeline_event(
            client.event_sink,
            "batch_halved",
            phase=active_cfg.phase,
            sliceLabel=label,
            batchSize=size,
            reason=abort.stop_reason.value,
            overflowKind=abort.overflow_kind,
        )

    with client.brief_chars_scope(active_cfg.brief_chars):
        for batch_idx, batch in enumerate(batches, start=1):
            chunks = run_halving_batches(
                batch,
                lambda slice_items, label: _run_batched_slice(
                    client, slice_items, active_cfg, label, reasks_used
                ),
                telemetry=client.telemetry,
                label_prefix=f"batch{batch_idx}_of_{len(batches)}",
                on_halve=_on_halve,
            )
            for chunk in chunks:
                resolved.extend(chunk)
    return resolved


def _index_reply_items(
    parsed: Mapping[str, Any], *, id_keys: tuple[str, ...] = ("id",)
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    raw = parsed.get("items")
    if not isinstance(raw, list):
        return {}, set()
    indexed: dict[str, dict[str, Any]] = {}
    dups: set[str] = set()
    for entry in raw:
        if isinstance(entry, dict) and (
            eid := next((val for key in id_keys if (val := str(entry.get(key) or "").strip())), "")
        ):
            if eid in indexed:
                dups.add(eid)
            else:
                indexed[eid] = entry
    return indexed, dups


def _check_item(
    item: dict[str, Any],
    answer: dict[str, Any] | None,
    validate_item: Callable[[dict[str, Any], dict[str, Any]], str | None] | None,
) -> str | None:
    if answer is None:
        return f"batch reply omitted item id {item['id']!r}"
    return validate_item(item, answer) if validate_item is not None else None


def _reask_single_item(
    client: BatchModelClient,
    item: dict[str, Any],
    config: BatchExecutionConfig,
    prior_error: str,
) -> tuple[dict[str, Any], CallRecord]:
    client.telemetry.item_reasks += 1
    item_id = str(item["id"])
    clean_error = sanitize_prompt_text(prior_error, strip_roots=client.strip_roots)
    prompt = (
        f"{config.build_prompt([item])}\n"
        f"SINGLE-ITEM RE-ASK for id={item_id!r}. Previous batch defect: {clean_error}. "
        f"Return `items` with EXACTLY one valid entry for id={item_id!r}.\n"
    )
    try:
        call = client.call_json(
            phase=f"{config.phase}_reask",
            slice_label=item_id,
            user_prompt=prompt,
            use_shared_prefix=config.use_shared_prefix,
            response_schema=config.response_schema,
        )
    except HarnessAbort as abort:
        if abort.stop_reason is StopReason.SLICE_OVERFLOW and abort.overflow_kind is not None:
            raise HarnessAbort(
                StopReason.SLICE_OVERFLOW,
                f"{config.phase}: single-item re-ask exhausted budget for {item_id!r}: "
                f"{abort.detail}",
                overflow_kind=None,
            ) from abort
        raise
    by_id, dups = _index_reply_items(call.parsed_json, id_keys=config.id_keys)
    answer = None if item_id in dups else by_id.get(item_id)
    reask_validator = (
        config.accept_reask_validator
        if config.accept_reask_validator is not None
        else config.validate_item
    )
    err = (
        f"re-ask reply contained duplicate entries for item id {item_id!r}"
        if item_id in dups
        else _check_item(item, answer, reask_validator)
    )
    if err is not None or answer is None:
        raise HarnessAbort(
            StopReason.LLM_SCHEMA_INVALID,
            f"{config.phase}: single-item re-ask failed for {item_id!r}: {err}",
        )
    return answer, call


__all__ = [
    "OUTPUT_BUDGET_FRACTION",
    "OUTPUT_TOKENS_CARD",
    "OUTPUT_TOKENS_CARD_ANCHOR",
    "OUTPUT_TOKENS_COHERENCE",
    "OUTPUT_TOKENS_DEPENDENT",
    "OUTPUT_TOKENS_FAMILY",
    "OUTPUT_TOKENS_GENERIC",
    "OUTPUT_TOKENS_INVARIANT",
    "OUTPUT_TOKENS_TRIAGE",
    "BatchExecutionConfig",
    "BatchModelClient",
    "BatchRunTelemetry",
    "CallRecord",
    "DualBoundSpec",
    "execute_batched_items",
    "max_items_by_output_budget",
    "needs_heading_range_batching",
    "normalize_quote_line",
    "pack_batches",
    "pack_heading_ranges",
    "run_halving_batches",
    "validate_quote_grounding",
]
