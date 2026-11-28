"""Guards for the response token-accounting engine.

These are the direct tests that were removed with the rest of the old token module in
``d36109038``. The vendored-vocabulary guard they carried lives in ``test_cold_start.py``
and is not repeated here; this module keeps the two contracts that only the engine can
prove: each counter names what it is, and a finalized payload's ``tokens`` field recounts
to itself.
"""

from __future__ import annotations

import json
from typing import Any

from agents_remember.mcp import SERVER_VERSION
from agents_remember.models.base import ResponseModel
from agents_remember.models.tokens import (
    DEFAULT_TOKEN_COUNTER,
    ApproximateTokenCounter,
    TiktokenTokenCounter,
    count_response_tokens,
    finalize_payload_tokens,
    response_payload,
)


class _ProbeResponse(ResponseModel):
    """A minimal modeled response for the serializer and the token metadata."""

    server: str
    version: str


def _canonical_json(payload: dict) -> str:
    """The module's canonical JSON form, restated for the assertions."""

    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def test_approximate_counter_names_itself_inexact_and_counts_compact_json() -> None:
    counter = ApproximateTokenCounter()
    payload: dict[str, Any] = {"ok": True, "operation": "ping", "value": "x" * 40}

    assert counter.name == "approx:json_chars_div_4"
    assert counter.exact is False
    assert counter.count(payload) == max(1, (len(_canonical_json(payload)) + 3) // 4)
    assert counter.count(payload) == counter.count(payload)


def test_default_counter_is_the_exact_o200k_encoding() -> None:
    assert isinstance(DEFAULT_TOKEN_COUNTER, TiktokenTokenCounter)
    assert DEFAULT_TOKEN_COUNTER.name == "tiktoken:o200k_base"
    assert DEFAULT_TOKEN_COUNTER.exact is True


def test_finalize_stamps_metadata_and_recounts_the_exact_payload() -> None:
    payload: dict[str, Any] = {"ok": True, "operation": "ping"}
    returned = finalize_payload_tokens(payload)

    assert returned is payload
    assert payload["tokenizer"] == "tiktoken:o200k_base"
    assert payload["tokenCountExact"] is True
    assert payload["tokens"] > 0
    assert payload["tokens"] == DEFAULT_TOKEN_COUNTER.count(payload)


def test_finalize_recounts_with_the_approximate_counter_too() -> None:
    counter = ApproximateTokenCounter()
    payload = finalize_payload_tokens({"ok": True, "operation": "ping"}, token_counter=counter)

    assert payload["tokenizer"] == counter.name
    assert payload["tokenCountExact"] is False
    assert payload["tokens"] == counter.count(payload)
    assert count_response_tokens(payload, token_counter=counter) == counter.count(payload)


def test_response_payload_counts_the_serialized_model() -> None:
    response = _ProbeResponse(ok=True, server="agents-remember", version=SERVER_VERSION)
    payload = response_payload(response)

    assert payload["server"] == "agents-remember"
    assert payload["version"] == SERVER_VERSION
    assert payload["tokenizer"] == "tiktoken:o200k_base"
    assert payload["tokens"] > 0
    assert payload["tokens"] == DEFAULT_TOKEN_COUNTER.count(payload)
