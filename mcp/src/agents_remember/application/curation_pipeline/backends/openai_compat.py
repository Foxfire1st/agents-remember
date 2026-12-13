"""One OpenAI-compatible HTTP backend: the pipeline's single local-AI plugin.

The request is the chat-completions shape a local server (llama.cpp, vLLM, Ollama, a hosted
gateway in front of them) already speaks. Server-specific fields travel in exactly one
pass-through object, ``extra_body``; this module enumerates no provider knob of its own. The
call's own keys — model, messages, temperature, max_tokens — always win over a duplicate in
``extra_body``, and no response format is forced: a thinking model writes its ``<think>`` block
and answers JSON in the text, and a server that wants a grammar states it in ``extra_body``.

Every call is validated against ``prompt_budget()`` before any network request is sent: an
over-budget prompt fails closed as ``slice_overflow`` without silently truncating ``shared_prefix``
or user prompts. A timeout, ``429`` and ``5xx`` are retried a bounded number of times; ``400``,
``401`` and ``403`` are final at once and redacted of the API key before truncation.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from agents_remember.application.curation_pipeline.backends.json_extract import (
    JsonExtraction,
    extract_json,
)
from agents_remember.application.curation_pipeline.backends.token_gate import (
    check_request_budget,
    compute_prompt_budget,
    profile_fingerprint_with_digest,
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


@dataclass(frozen=True, slots=True)
class _Exchange:
    """One HTTP exchange's usable parts, or the failure that ended it."""

    text: str = ""
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    error: str | None = None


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
        # Fail closed at construction if max_context / max_tokens leave < 8,192 prompt tokens.
        self.prompt_budget()

    @property
    def default_max_tokens(self) -> int:
        return self._profile.max_tokens

    @property
    def max_items_per_batch(self) -> int:
        return self._profile.effective_max_items_per_batch

    def prompt_budget(self, reserve_output_tokens: int | None = None) -> int:
        output_reserve = (
            reserve_output_tokens if reserve_output_tokens is not None else self._profile.max_tokens
        )
        return compute_prompt_budget(self._profile.max_context, output_reserve, overhead_tokens=0)

    def profile_fingerprint(self) -> dict[str, Any]:
        return profile_fingerprint_with_digest(
            {
                "kind": self._profile.kind,
                "baseUrl": self._profile.base_url,
                "model": self._profile.model,
                "maxContext": self._profile.max_context,
                "maxTokens": self._profile.max_tokens,
                "maxItemsPerBatch": self.max_items_per_batch,
                "reuseSession": False,
                "harnessOverheadTokens": 0,
                "extraBody": dict(sorted(self._profile.extra_body.items())),
            }
        )

    def complete_json(self, request: LLMCallRequest) -> LLMCallResult:
        started = self._clock()
        budget_check = check_request_budget(
            request,
            budget=self.prompt_budget(request.max_tokens),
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
                return _result(started, self._clock(), exchange=exchange, retries=json_retries)
            extraction = self._extract(request, exchange.text)
            if extraction.valid or json_retries >= request.max_json_retries:
                return _result(
                    started,
                    self._clock(),
                    exchange=exchange,
                    extraction=extraction,
                    retries=json_retries,
                )
            json_retries += 1
            messages = [
                *messages,
                {"role": "assistant", "content": exchange.text},
                {"role": "user", "content": _repair_prompt(extraction.error_detail)},
            ]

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
        while True:
            try:
                response = self._client_or_create().post(
                    self._url(), headers=self._headers(), json=self._payload(request, messages)
                )
            except httpx.TimeoutException:
                if attempt < _MAX_TRANSIENT_RETRIES:
                    attempt += 1
                    self._sleep(_RETRY_DELAY_SECONDS)
                    continue
                return _Exchange(error="timeout")
            except httpx.InvalidURL:
                return _Exchange(error="invalid_url: baseUrl is not a usable URL")
            except httpx.HTTPError as error:
                return _Exchange(error=f"transport_error: {type(error).__name__}")
            if response.status_code in _TRANSIENT_STATUS and attempt < _MAX_TRANSIENT_RETRIES:
                attempt += 1
                self._sleep(_RETRY_DELAY_SECONDS)
                continue
            return self._read_response(response)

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

    def _payload(self, request: LLMCallRequest, messages: list[dict[str, str]]) -> dict[str, Any]:
        max_tokens = (
            request.max_tokens if request.max_tokens is not None else self._profile.max_tokens
        )
        core: dict[str, Any] = {
            "model": self._profile.model,
            "messages": messages,
            "temperature": request.temperature,
            "max_tokens": max_tokens,
        }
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


def _parse_body(body: object) -> _Exchange:
    if not isinstance(body, dict):
        return _Exchange(error="response_not_json")
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return _Exchange(error="response_without_choices")
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        return _Exchange(error="response_without_content")
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    return _Exchange(
        text=content,
        finish_reason=_text(choices[0].get("finish_reason")),
        prompt_tokens=_int(usage.get("prompt_tokens")),
        completion_tokens=_int(usage.get("completion_tokens")),
        cached_tokens=_cached_tokens(body, usage),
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
            elapsed_seconds=elapsed,
            error=exchange.error,
            retries_used=retries,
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
    )
