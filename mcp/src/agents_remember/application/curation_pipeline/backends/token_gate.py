"""Count prompt tokens and compute each backend's exact prompt budget.

The count uses the repository's tiktoken dependency with an encoding chosen by the caller. The
load runs inside :func:`models.tokens.vendored_vocabulary_cache`, whose verified copy of the
shipped ``o200k_base`` vocabulary lets a cold or offline host count without a network fetch; an
encoding this package does not ship, or a vocabulary that cannot be read, resolves to a
deterministic four-characters-per-token estimate instead of a download.

Prompt budgeting is fail-closed with no silent fallback and no arbitrary 160K ceiling:
``max_context - output_reserve - overhead - PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS`` must be at
least ``MIN_PROMPT_BUDGET_TOKENS`` (8,192).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from functools import lru_cache
from typing import Any, Final

import tiktoken

from agents_remember.kernel.settings.prompt_budget import (
    MIN_PROMPT_BUDGET_TOKENS,
    PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS,
    compute_curator_prompt_budget,
)
from agents_remember.models.curation_pipeline import LLMCallRequest
from agents_remember.models.tokens import vendored_vocabulary_cache

__all__ = [
    "DEFAULT_ENCODING",
    "MIN_PROMPT_BUDGET_TOKENS",
    "PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS",
    "check_request_budget",
    "compute_prompt_budget",
    "count_tokens",
    "profile_fingerprint_with_digest",
    "sanitize_extra_body_for_fingerprint",
    "sanitize_profile_fingerprint",
]

DEFAULT_ENCODING: Final[str] = "o200k_base"
_FALLBACK_CHARS_PER_TOKEN: Final[int] = 4


class _RedactedExtraBody(dict[str, Any]):
    """Internal marker dict emitted solely by ``sanitize_extra_body_for_fingerprint``."""


@lru_cache(maxsize=4)
def _encoding(name: str) -> tiktoken.Encoding:
    """Load one encoding against the package's verified vocabulary; never a download."""
    with vendored_vocabulary_cache(name):
        return tiktoken.get_encoding(name)


def count_tokens(text: str, *, encoding: str = DEFAULT_ENCODING) -> int:
    """The token count of ``text`` in ``encoding``, or a deterministic estimate without it.

    A cold, corrupt or unshipped vocabulary is not a call failure: the estimate keeps the gate
    honest on a host that cannot load the encoding, and it never reaches the network.
    """
    if not text:
        return 0
    try:
        return len(_encoding(encoding).encode(text, disallowed_special=()))
    except (KeyError, ValueError, OSError):
        return _estimate_tokens(text)


def _estimate_tokens(text: str) -> int:
    """Four characters per token, rounded up: stable across runs and never zero for text."""
    return max(1, -(-len(text) // _FALLBACK_CHARS_PER_TOKEN))


def compute_prompt_budget(
    max_context: int,
    max_tokens: int,
    *,
    overhead_tokens: int = 0,
) -> int:
    """Available input prompt tokens for one call, failing closed if below 8,192."""
    return compute_curator_prompt_budget(max_context, max_tokens, overhead_tokens=overhead_tokens)


def sanitize_extra_body_for_fingerprint(extra_body: Mapping[str, Any]) -> dict[str, Any]:
    """Replace raw ``extraBody`` values with sorted key names plus a canonical SHA-256 digest."""
    if isinstance(extra_body, _RedactedExtraBody):
        return _RedactedExtraBody(extra_body)
    ordered = {str(k): extra_body[k] for k in sorted(extra_body, key=str)}
    canonical = json.dumps(
        ordered, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return _RedactedExtraBody({"keys": list(ordered.keys()), "sha256": digest})


def sanitize_profile_fingerprint(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Ensure ``extraBody`` / ``extra_body`` values are redacted to key names + SHA-256 digest."""
    out = dict(fields)
    changed = False
    for key in ("extraBody", "extra_body"):
        if key not in out:
            continue
        raw = out[key]
        if isinstance(raw, _RedactedExtraBody):
            continue
        if isinstance(raw, Mapping):
            out[key] = sanitize_extra_body_for_fingerprint(raw)
        else:
            canonical = json.dumps(
                raw, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str
            )
            out[key] = _RedactedExtraBody(
                {"keys": [], "sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest()}
            )
        changed = True
    if changed and "sha256" in out:
        body = {k: v for k, v in out.items() if k != "sha256"}
        canonical = json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str
        )
        out["sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return out


def profile_fingerprint_with_digest(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Attach a canonical SHA-256 digest over sorted sanitized profile fields."""
    sanitized = sanitize_profile_fingerprint(fields)
    body = {k: v for k, v in sanitized.items() if k != "sha256"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {**body, "sha256": digest}


def check_request_budget(
    request: LLMCallRequest,
    *,
    budget: int,
    fingerprint: Mapping[str, Any],
) -> tuple[int, int, int] | str:
    """Return ``(sys, prefix, user)`` token counts or a fail-closed ``slice_overflow`` error."""
    sys_tokens = count_tokens(request.system_prompt)
    prefix_tokens = count_tokens(request.shared_prefix)
    user_tokens = count_tokens(request.user_prompt)
    total = sys_tokens + prefix_tokens + user_tokens
    if total > budget:
        safe_fp = sanitize_profile_fingerprint(fingerprint)
        profile_summary = json.dumps(safe_fp, sort_keys=True, separators=(",", ":"))
        return (
            f"slice_overflow: prompt tokens {total} exceed prompt_budget {budget} "
            f"(system={sys_tokens}, shared_prefix={prefix_tokens}, user={user_tokens}, "
            f"profile={profile_summary})"
        )
    return sys_tokens, prefix_tokens, user_tokens
