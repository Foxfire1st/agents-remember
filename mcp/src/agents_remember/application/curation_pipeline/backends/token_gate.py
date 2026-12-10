"""Count prompt tokens and bound one verbatim synthesis inside a backend's context window.

The count uses the repository's tiktoken dependency with an encoding chosen by the caller. The
load runs inside :func:`models.tokens.vendored_vocabulary_cache`, whose verified copy of the
shipped ``o200k_base`` vocabulary is what lets a cold or offline host count without a network
fetch; an encoding this package does not ship, or a vocabulary that cannot be read, resolves to
a deterministic four-characters-per-token estimate instead of a download. The cap is the room a
verbatim synthesis may take: the window, less the reply the call may use, less whatever harness
overhead the caller states (a host seat's own prompt; nothing for a direct HTTP server), never
below the floor that keeps a reviewable realisation intact, never above the ceiling where a
single synthesis stops being reviewable, and never more than a window smaller than the floor
actually leaves.
"""

from __future__ import annotations

from functools import lru_cache

import tiktoken

from agents_remember.models.tokens import vendored_vocabulary_cache

DEFAULT_ENCODING = "o200k_base"
# A verbatim synthesis below this many tokens cannot hold a reviewable realisation of the chunk.
VERBATIM_SYNTH_FLOOR = 64_000
# A synthesis above this many tokens is split instead of handed to one call.
VERBATIM_SYNTH_CEILING = 160_000
_FALLBACK_CHARS_PER_TOKEN = 4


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


def compute_verbatim_synth_cap(
    max_context: int | None,
    max_tokens: int,
    *,
    overhead_tokens: int = 0,
    floor: int = VERBATIM_SYNTH_FLOOR,
    ceiling: int = VERBATIM_SYNTH_CEILING,
) -> int:
    """The room a verbatim synthesis may take, clamped to the floor and the ceiling.

    An unknown window (``max_context`` is ``None``) takes the floor: the cap is a floor promise,
    so a backend that cannot state its window never hands over less than a reviewable synthesis.
    A known window is the window less the reply and the overhead the caller's harness spends;
    only a host seat passes overhead, because only a host seat carries a harness prompt. A
    window too small for the floor never yields more than the window actually leaves, so the
    cap is never larger than the context the model really has.
    """
    if max_context is None:
        return floor
    room = max_context - max_tokens - overhead_tokens
    if room >= floor:
        return min(ceiling, room)
    return max(1, room)
