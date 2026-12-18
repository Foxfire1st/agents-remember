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
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from agents_remember.application.curation_pipeline.backends.protocol import CurationModelBackend
from agents_remember.application.curation_pipeline.backends.token_gate import count_tokens
from agents_remember.models.curation_pipeline import LLMCallRequest

from .card_editor import HeadingSection
from .config import HarnessAbort, PipelineEventSink, StopReason, emit_pipeline_event
from .prompts import sanitize_prompt_text

#: Per-item output-token estimates governing the 45% output-budget rail.
OUTPUT_TOKENS_INVARIANT: Final[int] = 1_200
OUTPUT_TOKENS_CARD: Final[int] = 800
OUTPUT_TOKENS_FAMILY: Final[int] = 800
OUTPUT_TOKENS_DEPENDENT: Final[int] = 800
OUTPUT_TOKENS_GENERIC: Final[int] = 800
OUTPUT_TOKENS_COHERENCE: Final[int] = 400
OUTPUT_TOKENS_CARD_ANCHOR: Final[int] = 150
OUTPUT_TOKENS_REF_HUNK: Final[int] = 300
MAX_STALE_REFS_PER_CHUNK: Final[int] = 24
OUTPUT_BUDGET_FRACTION: Final[float] = 0.45

_WHITESPACE = re.compile(r"\s+")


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
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    elapsed_seconds: float = 0.0
    retries_used: int = 0
    shared_prefix_used: bool = False

    def to_document(self) -> dict[str, Any]:
        return {
            "callId": self.call_id,
            "phase": self.phase,
            "sliceLabel": self.slice_label,
            "promptSha256": self.prompt_sha256,
            "promptTokens": self.prompt_tokens,
            "completionTokens": self.completion_tokens,
            "cachedTokens": self.cached_tokens,
            "elapsedSeconds": round(self.elapsed_seconds, 3),
            "retriesUsed": self.retries_used,
            "sharedPrefixUsed": self.shared_prefix_used,
        }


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
    """True when one card's dirty/stale anchors exceed 45% of ``max_output_tokens``."""
    return anchor_count * OUTPUT_TOKENS_CARD_ANCHOR > int(
        max_output_tokens * OUTPUT_BUDGET_FRACTION
    )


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


_REAL_DIFF_HEADER_RES = (
    re.compile(r"^diff --git [^\s]+ [^\s]+"),
    re.compile(r"^index [0-9a-f]{7,}\.\.[0-9a-f]{7,}(?: \d+)?$"),
    re.compile(r"^--- (?:a/|/dev/null)"),
    re.compile(r"^\+\+\+ (?:b/|/dev/null)"),
    re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@"),
    re.compile(r"^(?:new|deleted) file mode \d+$"),
    re.compile(r"^(?:old|new) mode \d+$"),
    re.compile(r"^(?:similarity|dissimilarity) index \d+%$"),
    re.compile(r"^(?:rename|copy) (?:from|to) .+$"),
    re.compile(r"^\\ No newline at end of file$"),
)
_HUNK_BOUNDARY_RE = re.compile(r"^(?:diff --git |@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@)")
_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


def _is_diff_header(line: str) -> bool:
    """Match only genuine git unified-diff headers, never code lines."""
    return any(pattern.match(line) for pattern in _REAL_DIFF_HEADER_RES)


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
    return len(_WORD_TOKEN_RE.findall(text))


def _diff_segments(diff_text: str) -> list[list[str]]:
    """Split one file's unified diff into hunk-bounded runs of normalized body lines."""
    segments: list[list[str]] = []
    current: list[str] = []
    for line in diff_text.splitlines():
        if _HUNK_BOUNDARY_RE.match(line):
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
    q_norm = _WHITESPACE.sub(" ", quote_line)
    c_norm = _WHITESPACE.sub(" ", corpus_line)
    idx = c_norm.find(q_norm)
    while idx != -1:
        end = idx + len(q_norm)
        left_ok = idx == 0 or not (c_norm[idx - 1].isalnum() or c_norm[idx - 1] == "_")
        right_ok = end == len(c_norm) or not (c_norm[end].isalnum() or c_norm[end] == "_")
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

    @property
    def prompt_budget(self) -> int:
        return self.backend.prompt_budget()

    @property
    def default_max_tokens(self) -> int:
        return self.backend.default_max_tokens

    @property
    def max_items_per_batch(self) -> int:
        return self.backend.max_items_per_batch

    def _abort_failed_result(self, phase: str, slice_label: str, result: Any) -> None:
        err = result.error or "backend_error"
        if err == "permission_refused" or result.tool_calls_detected:
            raise HarnessAbort(StopReason.PERMISSION_REFUSED, f"{phase}:{slice_label}: {err}")
        if err.startswith("slice_overflow"):
            self.telemetry.slice_overflows += 1
            raise HarnessAbort(StopReason.SLICE_OVERFLOW, f"{phase}:{slice_label}: {err}")
        if err == "json_invalid":
            raise HarnessAbort(
                StopReason.LLM_SCHEMA_INVALID,
                f"{phase}:{slice_label}: invalid JSON ({result.json_error_detail})",
            )
        raise HarnessAbort(StopReason.BACKEND_ERROR, f"{phase}:{slice_label}: {err}")

    def _emit_call_completed(
        self, phase: str, slice_label: str, call_id: str, result: Any, *, error: str | None = None
    ) -> None:
        fields: dict[str, Any] = {
            "callId": call_id,
            "phase": phase,
            "sliceLabel": slice_label,
            "ok": error is None,
            "elapsedSeconds": round(result.elapsed_seconds, 3),
            "retriesUsed": result.retries_used,
        }
        if error is None:
            fields.update(
                promptTokens=result.prompt_tokens,
                completionTokens=result.completion_tokens,
                cachedTokens=result.cached_tokens,
            )
        else:
            fields["error"] = error
        emit_pipeline_event(self.event_sink, "call_completed", **fields)

    def call_json(
        self,
        *,
        phase: str,
        slice_label: str,
        user_prompt: str,
        use_shared_prefix: bool = True,
    ) -> CallRecord:
        """Execute one JSON call through the backend, checking budget fail-closed first."""
        prefix = self.shared_prefix if use_shared_prefix else ""
        budget = self.backend.prompt_budget()
        sys_tok = count_tokens(self.system_prompt)
        prefix_tok = count_tokens(prefix)
        user_tok = count_tokens(user_prompt)
        if sys_tok + prefix_tok + user_tok > budget:
            self.telemetry.slice_overflows += 1
            raise HarnessAbort(
                StopReason.SLICE_OVERFLOW,
                f"{phase}:{slice_label}: prompt tokens {sys_tok + prefix_tok + user_tok} exceed "
                f"prompt_budget {budget} (system={sys_tok}, shared_prefix={prefix_tok}, "
                f"user={user_tok}, profile={self.backend.profile_fingerprint()})",
            )
        call_id = f"{self.call_id_prefix}call-{len(self.calls) + 1:04d}"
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
        )
        emit_pipeline_event(
            self.event_sink,
            "call_started",
            callId=call_id,
            phase=phase,
            sliceLabel=slice_label,
            promptTokens=sys_tok + prefix_tok + user_tok,
            budget=budget,
        )
        result = self.backend.complete_json(request)
        if not result.ok:
            self._emit_call_completed(
                phase, slice_label, call_id, result, error=str(result.error or "backend_error")
            )
            self._abort_failed_result(phase, slice_label, result)
        parsed = result.parsed_json
        if not isinstance(parsed, dict):
            self._emit_call_completed(
                phase,
                slice_label,
                call_id,
                result,
                error=f"expected_json_object:{type(parsed).__name__}",
            )
            raise HarnessAbort(
                StopReason.LLM_SCHEMA_INVALID,
                f"{phase}:{slice_label}: expected top-level JSON object, got {type(parsed).__name__}",
            )
        self._emit_call_completed(phase, slice_label, call_id, result)
        record = CallRecord(
            call_id=call_id,
            phase=phase,
            slice_label=slice_label,
            prompt_sha256=prompt_sha,
            parsed_json=parsed,
            raw_text=result.raw_text,
            reasoning_text=str(parsed.get("reasoning") or ""),
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            cached_tokens=result.cached_tokens,
            elapsed_seconds=result.elapsed_seconds,
            retries_used=result.retries_used,
            shared_prefix_used=bool(prefix),
        )
        self.calls.append(record)
        return record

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


def _pack_with_fallback(
    client: BatchModelClient,
    items: Sequence[dict[str, Any]],
    config: BatchExecutionConfig,
) -> tuple[list[list[dict[str, Any]]], Callable[[Sequence[dict[str, Any]]], str], bool]:
    use_shared = bool(config.use_shared_prefix and client.shared_prefix)
    prompt_fn = config.build_prompt
    sys_tok = count_tokens(client.system_prompt)
    prefix_tok = count_tokens(client.shared_prefix) if use_shared else 0
    try:
        batches = pack_batches(
            items,
            render_item=lambda it: prompt_fn([it]),
            spec=DualBoundSpec(
                prompt_budget=client.prompt_budget,
                overhead_tokens=sys_tok + prefix_tok + 1_024,
                max_output_tokens=client.default_max_tokens,
                est_output_per_item=config.est_output_per_item,
                max_items_per_batch=client.max_items_per_batch,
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
            max_items_per_batch=client.max_items_per_batch,
            label=f"{config.phase}_no_prefix",
        ),
    )
    return batches, fallback_fn, False


def execute_batched_items(
    client: BatchModelClient,
    items: Sequence[dict[str, Any]],
    config: BatchExecutionConfig,
) -> list[tuple[dict[str, Any], dict[str, Any], CallRecord]]:
    """Pack items under dual bounds, validate 1:1 IDs, and run bounded single-item re-asks."""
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
    )
    resolved: list[tuple[dict[str, Any], dict[str, Any], CallRecord]] = []
    for batch_idx, batch in enumerate(batches, start=1):
        call = client.call_json(
            phase=active_cfg.phase,
            slice_label=f"batch{batch_idx}_of_{len(batches)}",
            user_prompt=prompt_fn(batch),
            use_shared_prefix=use_shared,
        )
        by_id = _index_reply_items(call.parsed_json)
        for item in batch:
            item_id = str(item["id"])
            answer = by_id.get(item_id)
            err = _check_item(item, answer, active_cfg.validate_item)
            if err is None and answer is not None:
                resolved.append((item, answer, call))
                continue
            reask_answer, reask_call = _reask_single_item(
                client,
                item,
                active_cfg,
                err or f"omitted id {item_id!r}",
            )
            resolved.append((item, reask_answer, reask_call))
    return resolved


def _index_reply_items(parsed: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw = parsed.get("items")
    if not isinstance(raw, list):
        return {}
    indexed: dict[str, dict[str, Any]] = {}
    for entry in raw:
        if isinstance(entry, dict) and str(entry.get("id") or "").strip():
            indexed.setdefault(str(entry["id"]).strip(), entry)
    return indexed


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
    call = client.call_json(
        phase=f"{config.phase}_reask",
        slice_label=item_id,
        user_prompt=prompt,
        use_shared_prefix=config.use_shared_prefix,
    )
    answer = _index_reply_items(call.parsed_json).get(item_id)
    reask_validator = (
        config.accept_reask_validator
        if config.accept_reask_validator is not None
        else config.validate_item
    )
    err = _check_item(item, answer, reask_validator)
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
    "validate_quote_grounding",
]
