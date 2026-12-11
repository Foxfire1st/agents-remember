"""The bounded model-call client: one request, one parsed JSON answer, one ledger row.

The client owns no transport. It builds a deterministic call identity, reuses the leaf's shared
prefix when the backend supports prefix caching, refuses an answer that is not the JSON object the
phase asked for, and records the whole exchange in the provenance ledger before returning it.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from agents_remember.application.curation_pipeline.backends.protocol import CurationModelBackend
from agents_remember.application.curation_pipeline.backends.token_gate import count_tokens
from agents_remember.models.curation_pipeline import LLMCallRequest, LLMCallResult

from .config import HarnessAbort, StopReason


@dataclass(frozen=True, slots=True)
class TokenCount:
    """A measured count with the encoding that produced it."""

    tokens: int
    encoding: str = "o200k_base"


@dataclass(frozen=True, slots=True)
class ModelCallSpec:
    """Typed request parameters for one bounded JSON model call."""

    phase: str
    slice_label: str
    system_prompt: str
    user_prompt: str
    expect_json: bool = True
    max_tokens: int | None = None
    use_leaf_prefix: bool = True
    cap_override: int | None = None


@dataclass(frozen=True, slots=True)
class PromptTokenGate:
    """The two prompt bounds a phase partitions against, and the counter it uses."""

    slice_token_cap: int
    chunk_token_target: int

    def count_text(self, text: str) -> TokenCount:
        return TokenCount(tokens=count_tokens(text))

    def count_messages(self, messages: list[dict[str, str]]) -> int:
        return sum(count_tokens(message.get("content", "")) for message in messages)

    def partition_items(
        self,
        items: list[Any],
        *,
        render_item: Any,
        base_overhead_tokens: int,
        slice_label: str,
    ) -> list[list[Any]]:
        """Pack items into groups whose rendered size, plus the overhead, fits one call."""

        budget = max(1, min(self.chunk_token_target, self.slice_token_cap) - base_overhead_tokens)
        hard_budget = self.slice_token_cap - base_overhead_tokens
        if hard_budget <= 0:
            raise HarnessAbort(
                StopReason.SLICE_OVERFLOW,
                f"slice {slice_label!r} spends {base_overhead_tokens} tokens before its first item, "
                f"above the {self.slice_token_cap}-token cap",
            )
        chunks: list[list[Any]] = []
        current: list[Any] = []
        current_tokens = 0
        for item in items:
            item_tokens = count_tokens(render_item(item))
            if item_tokens > hard_budget:
                raise HarnessAbort(
                    StopReason.SLICE_OVERFLOW,
                    f"one item in slice {slice_label!r} needs {item_tokens} tokens plus "
                    f"{base_overhead_tokens} overhead, above the {self.slice_token_cap}-token cap",
                )
            if current and current_tokens + item_tokens > budget:
                chunks.append(current)
                current = []
                current_tokens = 0
            current.append(item)
            current_tokens += item_tokens
        if current:
            chunks.append(current)
        return chunks


@dataclass(frozen=True, slots=True)
class CallRecord:
    """One completed model call, ready to be written to the ledger."""

    call_id: str
    phase: str
    slice_label: str
    prompt_sha256: str
    reasoning_text: str
    parsed_json: dict[str, Any]
    raw_text: str
    ok: bool
    error: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    elapsed_seconds: float = 0.0
    retries_used: int = 0
    cycle: int = 0

    def to_document(self) -> dict[str, Any]:
        return {
            "callId": self.call_id,
            "phase": self.phase,
            "sliceLabel": self.slice_label,
            "promptSha256": self.prompt_sha256,
            "reasoning": self.reasoning_text,
            "parsedJson": self.parsed_json,
            "rawText": self.raw_text,
            "ok": self.ok,
            "error": self.error,
            "promptTokens": self.prompt_tokens,
            "completionTokens": self.completion_tokens,
            "cachedTokens": self.cached_tokens,
            "elapsedSeconds": self.elapsed_seconds,
            "retriesUsed": self.retries_used,
            "cycle": self.cycle,
        }


@dataclass
class PipelineModelClient:
    """A backend plus the leaf's call accounting, default completion cap, and shared prefix."""

    backend: CurationModelBackend
    token_gate: PromptTokenGate
    ledger: Any | None = None
    leaf_shared_prefix: str | None = None
    default_max_tokens: int = 16_384
    phase_reasoning_budgets: dict[str, int] = field(default_factory=dict)
    _counter: int = 0
    calls: list[CallRecord] = field(default_factory=list)

    def set_leaf_shared_prefix(self, prefix: str | None) -> None:
        self.leaf_shared_prefix = prefix

    def prefix_tokens(self, system_prompt: str, *, use_leaf_prefix: bool = True) -> int:
        messages = [{"role": "system", "content": system_prompt}]
        if use_leaf_prefix and self.leaf_shared_prefix:
            messages.append({"role": "user", "content": self.leaf_shared_prefix})
        return self.token_gate.count_messages(messages)

    def build_messages(
        self, system_prompt: str, user_prompt: str, *, use_leaf_prefix: bool = True
    ) -> tuple[list[dict[str, str]], bool]:
        messages = [{"role": "system", "content": system_prompt}]
        shared = self.leaf_shared_prefix if use_leaf_prefix else None
        if shared:
            messages.append({"role": "user", "content": shared})
        messages.append({"role": "user", "content": user_prompt})
        return messages, bool(shared)

    def call_json(self, spec: ModelCallSpec) -> CallRecord:
        """Send one bounded call and return its parsed JSON object."""

        messages, shared_used = self.build_messages(
            spec.system_prompt, spec.user_prompt, use_leaf_prefix=spec.use_leaf_prefix
        )
        effective_cap = (
            spec.cap_override if spec.cap_override is not None else self.token_gate.slice_token_cap
        )
        est_tokens = self.token_gate.count_messages(messages)
        if est_tokens > effective_cap:
            raise HarnessAbort(
                StopReason.SLICE_OVERFLOW,
                f"{spec.phase}/{spec.slice_label} needs {est_tokens} tokens, above cap {effective_cap}",
            )
        self._counter += 1
        digest = hashlib.sha256(
            json.dumps(messages, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        call_id = f"{spec.phase}:{spec.slice_label}:{self._counter}:{digest[:12]}"
        effective_max_tokens = (
            spec.max_tokens if spec.max_tokens is not None else self.default_max_tokens
        )
        request = LLMCallRequest(
            phase=spec.phase,
            call_id=call_id,
            slice_key=f"{spec.phase}:{spec.slice_label}",
            system_prompt=spec.system_prompt,
            user_prompt=spec.user_prompt,
            shared_prefix=self.leaf_shared_prefix or "" if shared_used else "",
            max_tokens=effective_max_tokens,
            expect_json=spec.expect_json,
        )
        result = self.backend.complete_json(request)
        record = self._record(call_id, digest, spec, result)
        self.calls.append(record)
        if self.ledger is not None:
            self.ledger.record_call(record)
        if not record.ok:
            reason = StopReason.BACKEND_ERROR if result.error else StopReason.LLM_SCHEMA_INVALID
            raise HarnessAbort(
                reason,
                f"{spec.phase}/{spec.slice_label} refused: {record.error or 'unparsed JSON'}",
            )
        return record

    def _record(
        self, call_id: str, digest: str, spec: ModelCallSpec, result: LLMCallResult
    ) -> CallRecord:
        parsed = result.parsed_json if isinstance(result.parsed_json, dict) else None
        ok = bool(result.ok) and (parsed is not None or not spec.expect_json)
        reasoning = ""
        if parsed is not None:
            reasoning = str(parsed.get("reasoning") or parsed.get("reason") or "")
        return CallRecord(
            call_id=call_id,
            phase=spec.phase,
            slice_label=spec.slice_label,
            prompt_sha256=hashlib.sha256((digest + spec.user_prompt).encode("utf-8")).hexdigest(),
            reasoning_text=reasoning,
            parsed_json=parsed or {},
            raw_text=result.raw_text,
            ok=ok,
            error=result.error or (None if ok else result.json_error_detail),
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            cached_tokens=result.cached_tokens,
            elapsed_seconds=result.elapsed_seconds,
            retries_used=result.retries_used,
        )

    def verbatim_synth_cap(self, max_tokens: int) -> int:
        return self.backend.verbatim_synth_cap(max_tokens)

    def close(self) -> None:
        self.backend.close()


__all__ = [
    "CallRecord",
    "ModelCallSpec",
    "PipelineModelClient",
    "PromptTokenGate",
    "TokenCount",
]
