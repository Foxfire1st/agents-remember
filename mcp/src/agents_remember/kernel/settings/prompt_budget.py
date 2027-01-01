"""Single-owned fail-closed prompt budget calculation shared by kernel validation and backends."""

from __future__ import annotations

from typing import Final

from agents_remember.errors import CurationBackendError

#: Safety margin covering JSON protocol framing and tiktoken-vs-model tokenizer drift.
PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS: Final[int] = 4_096
#: Smallest usable prompt budget; smaller effective windows fail closed at startup.
MIN_PROMPT_BUDGET_TOKENS: Final[int] = 8_192


def compute_curator_prompt_budget(
    max_context: int,
    max_tokens: int,
    *,
    overhead_tokens: int = 0,
) -> int:
    """Available input prompt tokens for one call, failing closed if below 8,192."""
    if isinstance(max_context, bool) or not isinstance(max_context, int) or max_context <= 0:
        raise CurationBackendError(
            f"profile maxContext must be a positive integer, got {max_context!r}; "
            "set a finite positive maxContext in orchestration.curatorPipeline"
        )
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0:
        raise CurationBackendError(
            f"profile maxTokens must be a positive integer, got {max_tokens!r}"
        )
    if (
        isinstance(overhead_tokens, bool)
        or not isinstance(overhead_tokens, int)
        or overhead_tokens < 0
    ):
        raise CurationBackendError(
            f"profile harnessOverheadTokens must be a non-negative integer, got {overhead_tokens!r}"
        )
    budget = max_context - max_tokens - overhead_tokens - PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS
    if budget < MIN_PROMPT_BUDGET_TOKENS:
        raise CurationBackendError(
            f"profile prompt_budget is {budget} tokens (< {MIN_PROMPT_BUDGET_TOKENS} minimum): "
            f"maxContext={max_context} - maxTokens={max_tokens} - "
            f"harnessOverheadTokens={overhead_tokens} - "
            f"protocolMargin={PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS}; "
            "raise maxContext or lower maxTokens/harnessOverheadTokens"
        )
    return budget
