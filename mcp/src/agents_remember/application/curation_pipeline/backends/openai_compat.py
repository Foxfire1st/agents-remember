"""One OpenAI-compatible HTTP backend: the pipeline's single local-AI plugin.

The request is the chat-completions shape a local server (llama.cpp, vLLM, Ollama, a hosted
gateway in front of them) already speaks. Server-specific fields travel in exactly one
pass-through object, ``extra_body``; this module enumerates no provider knob of its own. The
call's own keys — model, messages, temperature, max_tokens, and response_format (when
``expect_json`` and ``structuredOutput`` are enabled) — always win over duplicates in
``extra_body``. If a server rejects ``json_schema`` with HTTP 400, the backend falls back
explicitly to ``json_object`` and never silently downgrades to unconstrained prose.

Reasoning channels (``message.reasoning_content`` / ``message.reasoning``) are read strictly
for telemetry and never mixed into JSON extraction; an empty ``content`` with reasoning text
and ``finish_reason == "length"`` returns typed ``reasoning_exhausted_tokens``. Every call is
validated against ``prompt_budget()`` before any network request is sent.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import httpx

from agents_remember.application.curation_pipeline.backends.json_extract import (
    JsonExtraction,
    extract_json,
)
from agents_remember.application.curation_pipeline.backends.token_gate import (
    check_request_budget,
    compute_prompt_budget,
    count_tokens,
    profile_fingerprint_with_digest,
    sanitize_extra_body_for_fingerprint,
)
from agents_remember.errors import CurationBackendError
from agents_remember.models.curation_pipeline import (
    LLMCallRequest,
    LLMCallResult,
    OpenAICompatProfileConfig,
)

_TRANSIENT_STATUS = frozenset({429, 500, 502, 503, 504})
_FINAL_STATUS = frozenset({400, 401, 403})
_MAX_TRANSIENT_RETRIES = 2
_RETRY_DELAY_SECONDS = 0.05
_REDACTED = "***"
_DETAIL_LIMIT = 400
_CONTEXT_OVERFLOW_CODES = frozenset(
    {
        "context_length_exceeded",
        "exceed_context_size_error",
        "prompt_too_long",
        "max_context_length_exceeded",
    }
)
_CONTEXT_OVERFLOW_MARKERS = (
    "context_length_exceeded",
    "exceed_context_size",
    "maximum context length",
    "context length",
    "context window",
    "prompt is too long",
    "prompt too long",
    "too many tokens",
    "exceeds the available context size",
)
_SCHEMA_REJECTION_MARKERS = (
    "response_format",
    "json_schema",
    "schema",
    "structured",
    "grammar",
)


@dataclass(frozen=True, slots=True)
class _Exchange:
    """One HTTP exchange's usable parts, or the failure that ended it."""

    text: str = ""
    reasoning: str | None = None
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    error: str | None = None
    json_error_detail: str | None = None
    used_schema_fallback: bool = False


class OpenAICompatBackend:
    """The one local-AI model backend: an HTTP client, a profile, and its bounded call loop."""

    def __init__(
        self,
        profile: OpenAICompatProfileConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._profile = profile
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._client: httpx.Client | None = None
        self._effective_structured_output: str = profile.structured_output
        # Fail closed at construction if max_context / max_tokens leave < 8,192 prompt tokens.
        self.prompt_budget()

    @property
    def default_max_tokens(self) -> int:
        return self._profile.effective_max_tokens

    @property
    def effective_structured_output(self) -> str:
        return self._effective_structured_output

    @property
    def max_items_per_batch(self) -> int:
        return self._profile.effective_max_items_per_batch

    def prompt_budget(self, reserve_output_tokens: int | None = None) -> int:
        output_reserve = (
            reserve_output_tokens
            if reserve_output_tokens is not None
            else self._profile.effective_max_tokens
        )
        return compute_prompt_budget(self._profile.max_context, output_reserve, overhead_tokens=0)

    def profile_fingerprint(self) -> dict[str, Any]:
        return profile_fingerprint_with_digest(
            {
                "kind": self._profile.kind,
                "baseUrl": self._profile.base_url,
                "model": self._profile.model,
                "maxContext": self._profile.max_context,
                "maxTokens": self._profile.effective_max_tokens,
                "maxItemsPerBatch": self.max_items_per_batch,
                "structuredOutput": self._profile.structured_output,
                "reuseSession": False,
                "harnessOverheadTokens": 0,
                "extraBody": sanitize_extra_body_for_fingerprint(self._profile.extra_body),
            }
        )

    def complete_json(self, request: LLMCallRequest) -> LLMCallResult:
        started = self._clock()
        budget = self.prompt_budget(request.max_tokens)
        budget_check = check_request_budget(
            request,
            budget=budget,
            fingerprint=self.profile_fingerprint(),
        )
        if isinstance(budget_check, str):
            return LLMCallResult(
                ok=False,
                elapsed_seconds=self._clock() - started,
                error=budget_check,
                retries_used=0,
            )
        messages = _messages(request)
        json_retries = 0
        while True:
            exchange = self._exchange(request, messages)
            if exchange.error is not None:
                if (
                    exchange.error == "json_invalid"
                    and request.expect_json
                    and json_retries < request.max_json_retries
                ):
                    next_messages = [
                        *messages,
                        {"role": "user", "content": _repair_prompt(exchange.json_error_detail)},
                    ]
                    if _messages_token_count(next_messages) > budget:
                        return LLMCallResult(
                            ok=False,
                            json_error_detail=exchange.json_error_detail,
                            elapsed_seconds=self._clock() - started,
                            error="prompt_budget_exceeded",
                            retries_used=json_retries,
                            reasoning_content=exchange.reasoning,
                        )
                    json_retries += 1
                    messages = next_messages
                    continue
                return _result(started, self._clock(), exchange=exchange, retries=json_retries)
            extraction = self._extract(request, exchange.text)
            if exchange.used_schema_fallback and (
                not request.expect_json or (extraction.valid and isinstance(extraction.value, dict))
            ):
                self._effective_structured_output = "json_object"
            if (
                extraction.valid
                or exchange.finish_reason == "length"
                or json_retries >= request.max_json_retries
            ):
                return _result(
                    started,
                    self._clock(),
                    exchange=exchange,
                    extraction=extraction,
                    retries=json_retries,
                )
            next_messages = [
                *messages,
                {"role": "assistant", "content": exchange.text},
                {"role": "user", "content": _repair_prompt(extraction.error_detail)},
            ]
            if _messages_token_count(next_messages) > budget:
                return LLMCallResult(
                    ok=False,
                    raw_text=exchange.text,
                    json_error_detail=extraction.error_detail,
                    finish_reason=exchange.finish_reason,
                    prompt_tokens=exchange.prompt_tokens,
                    completion_tokens=exchange.completion_tokens,
                    cached_tokens=exchange.cached_tokens,
                    elapsed_seconds=self._clock() - started,
                    error="prompt_budget_exceeded",
                    retries_used=json_retries,
                    reasoning_content=exchange.reasoning,
                )
            json_retries += 1
            messages = next_messages

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> OpenAICompatBackend:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def _extract(self, request: LLMCallRequest, text: str) -> JsonExtraction:
        if not request.expect_json:
            return JsonExtraction(valid=True)
        return extract_json(text)

    def _exchange(self, request: LLMCallRequest, messages: list[dict[str, str]]) -> _Exchange:
        attempt = 0
        active_mode = self._effective_structured_output
        trying_fallback = False
        while True:
            payload = self._payload(request, messages, structured_mode=active_mode)
            response, err = self._post_once(payload)
            if err is not None:
                if err == "timeout" and attempt < _MAX_TRANSIENT_RETRIES:
                    attempt += 1
                    self._sleep(_RETRY_DELAY_SECONDS)
                    continue
                return _Exchange(error=err)
            assert response is not None
            if response.status_code == 400:
                if _is_context_length_400(response):
                    return _Exchange(error="prompt_budget_exceeded")
                if (
                    not trying_fallback
                    and _uses_json_schema(payload)
                    and _is_schema_rejection_400(response)
                ):
                    # Explicit HTTP-400 capability fallback: verify json_object before caching.
                    active_mode = "json_object"
                    trying_fallback = True
                    continue
                return self._read_response(response)
            exhausted = _structured_length_exhaustion(response, api_key=self._api_key())
            if exhausted is not None:
                return exhausted
            if response.status_code in _TRANSIENT_STATUS and attempt < _MAX_TRANSIENT_RETRIES:
                attempt += 1
                self._sleep(_RETRY_DELAY_SECONDS)
                continue
            exchange = self._read_response(response)
            if trying_fallback and response.status_code == 200 and exchange.error is None:
                return replace(exchange, used_schema_fallback=True)
            return exchange

    def _post_once(self, payload: dict[str, Any]) -> tuple[httpx.Response | None, str | None]:
        try:
            response = self._client_or_create().post(
                self._url(), headers=self._headers(), json=payload
            )
            return response, None
        except httpx.TimeoutException:
            return None, "timeout"
        except httpx.InvalidURL:
            return None, "invalid_url: baseUrl is not a usable URL"
        except httpx.HTTPError as error:
            return None, f"transport_error: {type(error).__name__}"

    def _read_response(self, response: httpx.Response) -> _Exchange:
        if not response.is_success:
            return _Exchange(error=self._status_error(response))
        try:
            body = response.json()
        except ValueError:
            return _Exchange(error="response_not_json")
        return _parse_body(body)

    def _status_error(self, response: httpx.Response) -> str:
        # Redact the whole text first: a key that straddles the truncation boundary must never
        # survive as a partial key in the error.
        detail = self._detail(_redact(response.text, self._api_key()))
        kind = "final_status" if response.status_code in _FINAL_STATUS else "status_error"
        return f"{kind} {response.status_code}: {detail}"

    @staticmethod
    def _detail(text: str) -> str:
        compact = " ".join(text.split())
        return compact[:_DETAIL_LIMIT]

    def _payload(
        self,
        request: LLMCallRequest,
        messages: list[dict[str, str]],
        *,
        structured_mode: str | None = None,
    ) -> dict[str, Any]:
        max_tokens = (
            request.max_tokens
            if request.max_tokens is not None
            else self._profile.effective_max_tokens
        )
        core: dict[str, Any] = {
            "model": self._profile.model,
            "messages": messages,
            "temperature": request.temperature,
            "max_tokens": max_tokens,
        }
        mode = structured_mode if structured_mode is not None else self._effective_structured_output
        response_format = _response_format(request, mode)
        if response_format is not None:
            core["response_format"] = response_format
        # The single pass-through object sits underneath: server-specific fields travel as the
        # user wrote them, and the call's own keys always win over a stray duplicate.
        return {**dict(self._profile.extra_body), **core}

    def _url(self) -> str:
        return f"{self._profile.base_url.rstrip('/')}/chat/completions"

    def _headers(self) -> dict[str, str]:
        key = self._api_key()
        return {} if key is None else {"Authorization": f"Bearer {key}"}

    def _api_key(self) -> str | None:
        name = self._profile.api_key_env
        if name is None:
            return None
        key = os.environ.get(name, "")
        if not key.strip():
            raise CurationBackendError(
                f"orchestration.curatorPipeline profile {self._profile.model!r} names apiKeyEnv "
                f"{name!r}, but that environment variable is empty; set it or remove apiKeyEnv"
            )
        return key

    def _client_or_create(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                timeout=self._profile.timeout_seconds, transport=self._transport
            )
        return self._client


def _messages(request: LLMCallRequest) -> list[dict[str, str]]:
    """The stable prefix first, then the call's own user prompt: the 2-tier cache shape."""
    messages = [{"role": "system", "content": request.system_prompt}]
    if request.shared_prefix:
        messages.append({"role": "user", "content": request.shared_prefix})
    messages.append({"role": "user", "content": request.user_prompt})
    return messages


def _repair_prompt(detail: str | None) -> str:
    return (
        "Your previous reply was not valid JSON. Re-emit the ENTIRE complete JSON object formatted "
        "as 2-space indented multi-line JSON (do NOT minify onto one line), with no prose and no "
        f"code fences. The parser reported: {detail or 'no diagnostic'}"
    )


def _schema_name(phase: str) -> str:
    cleaned = "".join(
        ch if (ch.isascii() and (ch.isalnum() or ch in "_-")) else "_" for ch in phase
    ).strip("_")
    return (cleaned or "curation_response")[:64]


def _response_format(request: LLMCallRequest, mode: str) -> dict[str, Any] | None:
    if not request.expect_json or mode == "none":
        return None
    if mode == "json_schema" and request.response_schema is not None:
        return {
            "type": "json_schema",
            "json_schema": {
                "name": _schema_name(request.phase),
                "strict": False,
                "schema": request.response_schema,
            },
        }
    return {"type": "json_object"}


def _messages_token_count(messages: list[dict[str, str]]) -> int:
    return sum(count_tokens(msg.get("content", "")) for msg in messages)


def _uses_json_schema(payload: dict[str, Any]) -> bool:
    fmt = payload.get("response_format")
    return isinstance(fmt, dict) and fmt.get("type") == "json_schema"


def _error_fields_from_text(text: str) -> tuple[str, str, str, str]:
    try:
        body = json.loads(text)
    except ValueError:
        return "", "", "", text.lower()
    if not isinstance(body, dict):
        return "", "", "", text.lower()
    raw_err = body.get("error")
    err = raw_err if isinstance(raw_err, dict) else body
    code = str(err.get("code") or "").strip().lower()
    err_type = str(err.get("type") or "").strip().lower()
    param = str(err.get("param") or "").strip().lower()
    msg_parts = [str(err.get("message") or "").strip().lower()]
    if isinstance(raw_err, str):
        msg_parts.append(raw_err.strip().lower())
    msg = " ".join(part for part in msg_parts if part)
    if not (code or err_type or param or msg):
        msg = text.lower()
    return code, err_type, param, msg


def is_context_length_error_body(text: str) -> bool:
    """Return True when an HTTP-400 error body indicates context-length overflow."""
    code, err_type, _param, msg = _error_fields_from_text(text)
    if code in _CONTEXT_OVERFLOW_CODES or err_type in _CONTEXT_OVERFLOW_CODES:
        return True
    combined = f"{code} {err_type} {msg}"
    return any(marker in combined for marker in _CONTEXT_OVERFLOW_MARKERS)


def is_schema_rejection_error_body(text: str) -> bool:
    """Return True when an HTTP-400 error body rejects structured-output or schema mode."""
    code, err_type, param, msg = _error_fields_from_text(text)
    combined = f"{code} {err_type} {param} {msg}"
    return any(marker in combined for marker in _SCHEMA_REJECTION_MARKERS)


def _is_context_length_400(response: httpx.Response) -> bool:
    return is_context_length_error_body(response.text)


def _is_schema_rejection_400(response: httpx.Response) -> bool:
    return is_schema_rejection_error_body(response.text)


def _structured_length_exhaustion(
    response: httpx.Response, *, api_key: str | None = None
) -> _Exchange | None:
    """Classify gateway structured-output errors (e.g., Strata 502) into typed outcomes."""
    if response.is_success:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    err = body.get("error") if isinstance(body, dict) else None
    if (
        not isinstance(err, dict)
        or str(err.get("code") or err.get("type") or "") != "structured_output_failed"
    ):
        return None
    msg = str(err.get("message") or "")
    if "finish_reason=length" in msg:
        return _Exchange(finish_reason="length", error="reasoning_exhausted_tokens")
    detail = _redact(msg, api_key)[:_DETAIL_LIMIT] or "structured_output_failed"
    return _Exchange(error="json_invalid", json_error_detail=detail)


def _reasoning_text(message: dict[str, Any]) -> str | None:
    for key in ("reasoning_content", "reasoning"):
        value = message.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _parse_body(body: object) -> _Exchange:
    if not isinstance(body, dict):
        return _Exchange(error="response_not_json")
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return _Exchange(error="response_without_choices")
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return _Exchange(error="response_without_content")
    content = message.get("content")
    reasoning = _reasoning_text(message)
    finish_reason = _text(choices[0].get("finish_reason"))
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    tokens = (
        _int(usage.get("prompt_tokens")),
        _int(usage.get("completion_tokens")),
        _cached_tokens(body, usage),
    )
    empty_content = content is None or (isinstance(content, str) and not content.strip())
    if empty_content and reasoning and finish_reason == "length":
        return _Exchange(
            text="",
            reasoning=reasoning,
            finish_reason=finish_reason,
            prompt_tokens=tokens[0],
            completion_tokens=tokens[1],
            cached_tokens=tokens[2],
            error="reasoning_exhausted_tokens",
        )
    if not isinstance(content, str):
        return _Exchange(
            reasoning=reasoning,
            finish_reason=finish_reason,
            prompt_tokens=tokens[0],
            completion_tokens=tokens[1],
            cached_tokens=tokens[2],
            error="response_without_content",
        )
    return _Exchange(
        text=content,
        reasoning=reasoning,
        finish_reason=finish_reason,
        prompt_tokens=tokens[0],
        completion_tokens=tokens[1],
        cached_tokens=tokens[2],
    )


def _cached_tokens(body: dict[str, Any], usage: dict[str, Any]) -> int | None:
    """The server's own cache reading: OpenAI's details object or llama.cpp's timings."""
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and _int(details.get("cached_tokens")) is not None:
        return _int(details.get("cached_tokens"))
    timings = body.get("timings")
    if isinstance(timings, dict):
        return _int(timings.get("cache_n"))
    return None


def _int(value: object) -> int | None:
    return value if type(value) is int else None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _redact(text: str, key: str | None) -> str:
    return text if key is None else text.replace(key, _REDACTED)


def _result(
    started: float,
    ended: float,
    *,
    exchange: _Exchange,
    extraction: JsonExtraction | None = None,
    retries: int,
) -> LLMCallResult:
    elapsed = ended - started
    if exchange.error is not None:
        return LLMCallResult(
            ok=False,
            json_error_detail=exchange.json_error_detail,
            finish_reason=exchange.finish_reason,
            prompt_tokens=exchange.prompt_tokens,
            completion_tokens=exchange.completion_tokens,
            cached_tokens=exchange.cached_tokens,
            elapsed_seconds=elapsed,
            error=exchange.error,
            retries_used=retries,
            reasoning_content=exchange.reasoning,
        )
    parsed = extraction.value if extraction is not None else None
    valid = bool(extraction is not None and extraction.valid)
    return LLMCallResult(
        ok=valid,
        raw_text=exchange.text,
        parsed_json=parsed,
        json_valid=valid,
        json_preparse_used=bool(extraction is not None and extraction.preparse_used),
        json_preparse_reason=extraction.preparse_reason if extraction is not None else None,
        json_error_detail=extraction.error_detail if extraction is not None else None,
        finish_reason=exchange.finish_reason,
        prompt_tokens=exchange.prompt_tokens,
        completion_tokens=exchange.completion_tokens,
        cached_tokens=exchange.cached_tokens,
        elapsed_seconds=elapsed,
        error=None if valid else "json_invalid",
        retries_used=retries,
        reasoning_content=exchange.reasoning,
    )
