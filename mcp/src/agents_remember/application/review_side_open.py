"""One memory side of a review comparison, opened through the derived index of its tree.

**Scope.** This module owns exactly the two live-side opens of a comparison: what one side's
:class:`TreeKnowledge` is, and how the pair is opened beside each other. It reads no record, pins
no tree, records nothing and assembles no ``ReviewTrees``;
:mod:`agents_remember.application.review_tree_comparison` stays that owner and calls
:func:`open_side_pair`. :mod:`agents_remember.application.review_side_build` owns the manner in
which a cold pair is built.

**A cold pair is built in two children; everything else is opened here.** A never-opened leaf's
before and after indexes are both absent, and each side's build is CPU-bound Python: two threads of
one interpreter overlap but take longer than the pair built one after the other (the GIL serializes
them), while two processes finish in about the longer build. So a cold pair is built by two bounded
children, one per live side, and read back as one answer per side. A warm pair, a single missing
side, a side already declared unavailable and a failed shared cache cost no child at all: they are
opened in this thread, exactly as before.

**The pair keeps its shape.** The two sides are answered in :data:`SIDES` order, so the reply never
depends on which build finished first, and each side keeps its own outcome: a side that cannot be
indexed is that side's named ``unavailable-history`` and never replaces the other side's answer. The
first failure in :data:`SIDES` order is the one a raised failure reports.

**Why this is its own module.** The comparison module was already at the repository's hard file-size
rail, and this leaf's fan-out is one responsibility with one implementation (LRL-R01). It moved here
instead of growing that module.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path
from typing import Final, Literal

from agents_remember.application.review_side_build import (
    SideBuildError,
    SideOutcome,
    build_side_pair,
)
from agents_remember.memory.knowledge_index import KnowledgeIndexCache, MemoryTreeError
from agents_remember.models.knowledge.review_trees import (
    ReviewKnowledgeSide,
    ReviewTreeSideState,
    TreeKnowledge,
)
from agents_remember.serving.review_open_stages import SideReport, note_side

__all__ = ["SIDES", "open_side", "open_side_pair"]

#: The two memory sides of one comparison, in the order the reply carries them.
SIDES: Final = ("before", "after")


def open_side(  # noqa: PLR0913 -- the fault rides beside the side's own open inputs
    cache: KnowledgeIndexCache | None,
    repository: Path,
    side: Literal["before", "after"] | str,
    tree: str,
    unavailable: tuple[ReviewTreeSideState, str] | None,
    *,
    fault: Exception | None = None,
) -> TreeKnowledge:
    wire_side: Literal["before", "after"] = "before" if side == "before" else "after"
    if unavailable is not None:
        # A predeclared side keeps its own state and detail even when the shared
        # cache construction failed beside it (F19): the fault never overwrites it.
        state, detail = unavailable
        note_side(SideReport(side, cache="unavailable", state=state, tree=tree))
        return TreeKnowledge(
            wire=ReviewKnowledgeSide(side=wire_side, state=state, tree=tree, detail=detail),
            database=None,
        )
    if fault is not None:
        # The shared construction failed: this live side reports exactly what two
        # failed per-side constructions reported on BASE (F19) — its own tree and
        # the constructor's error, not a shared wording.
        note_side(SideReport(side, cache="unavailable", state="unavailable-history", tree=tree))
        return TreeKnowledge(
            wire=ReviewKnowledgeSide(
                side=wire_side,
                state="unavailable-history",
                tree=tree,
                detail=f"the memory tree {tree} cannot be indexed: {fault}",
            ),
            database=None,
        )
    assert cache is not None  # Live sides with no fault share one built cache.
    begin = time.monotonic()
    try:
        with cache.for_git_tree(repository, tree) as index:
            state = index.state
            database = index.database_path
    except (MemoryTreeError, OSError, ValueError) as error:
        note_side(SideReport(side, cache="unavailable", state="unavailable-history", tree=tree))
        return TreeKnowledge(
            wire=ReviewKnowledgeSide(
                side=wire_side,
                state="unavailable-history",
                tree=tree,
                detail=f"the memory tree {tree} cannot be indexed: {error}",
            ),
            database=None,
        )
    # The cache's own answer decides hit/miss; the index's own state decides partial. A reused
    # index carries no build span, so a warm open can never be reported as a build.
    reused = bool(getattr(cache, "last_outcome", None) and cache.last_outcome.reused)
    note_side(
        SideReport(
            side,
            cache=_cache_state(state.state, reused),
            state="available",
            tree=tree,
            build_started=None if reused else begin,
            build_finished=None if reused else time.monotonic(),
        )
    )
    return TreeKnowledge(
        wire=ReviewKnowledgeSide(
            side=wire_side,
            state="available",
            tree=tree,
            index_state=state.state,
            problems=state.problems,
        ),
        database=database,
    )


def _cache_state(index_state: str, reused: bool) -> str:
    """One side's cache state, in the table's own vocabulary."""

    if index_state == "partial":
        return "partial"
    return "hit" if reused else "miss"


def _child_cache(outcome: SideOutcome) -> str:
    """One child-built side's cache state: it was cold, and its answer says how it ended."""

    if outcome.kind == "unavailable":
        return "unavailable"
    return "partial" if outcome.state == "partial" else "miss"


def _child_state(outcome: SideOutcome) -> str:
    """One child-built side's final state, as the reply words it."""

    if outcome.kind == "built":
        return "available"
    return "unavailable-history" if outcome.kind == "unavailable" else "failed"


def open_side_pair(
    cache: KnowledgeIndexCache | None,
    repository: Path,
    trees: Mapping[str, str],
    sides_states: Mapping[str, tuple[ReviewTreeSideState, str]],
    fault: Exception | None,
) -> dict[str, TreeKnowledge]:
    """Open the two memory sides, in :data:`SIDES` order, building a cold pair in two children."""

    live = [side for side in SIDES if side not in sides_states]

    def opened_here() -> dict[str, TreeKnowledge]:
        return {
            side: open_side(
                cache, repository, side, trees[side], sides_states.get(side), fault=fault
            )
            for side in SIDES
        }

    if len(live) < 2 or cache is None or fault is not None:
        return opened_here()
    if len([side for side in live if _misses_shared_index(cache, repository, trees[side])]) < 2:
        # One side reuses its index, or cannot be read at all: at most one build, opened here.
        return opened_here()
    return _open_cold_pair(cache, repository, trees)


def _misses_shared_index(cache: KnowledgeIndexCache, repository: Path, tree: str) -> bool:
    try:
        return cache.misses_shared_index(repository, tree)
    except (MemoryTreeError, OSError, ValueError):
        # A tree this build cannot read is that side's own unavailable answer; the in-process
        # open names it, so it is no cold pair to fan out.
        return False


def _open_cold_pair(
    cache: KnowledgeIndexCache, repository: Path, trees: Mapping[str, str]
) -> dict[str, TreeKnowledge]:
    outcomes = build_side_pair(cache.directory, repository, trees, master=cache.master)
    opened: dict[str, TreeKnowledge] = {}
    failure: SideBuildError | None = None
    for side in SIDES:
        outcome = outcomes[side]
        # Both sides were cold before the spawn, so each side's cache state is the child's own
        # outcome: a built index is a miss (or a partial build), a typed failure is unavailable,
        # and the span is the parent's reading of that child's spawn and its answer.
        note_side(
            SideReport(
                side,
                cache=_child_cache(outcome),
                state=_child_state(outcome),
                tree=trees[side],
                build_started=outcome.started_at,
                build_finished=outcome.finished_at,
            )
        )
        if outcome.kind == "built":
            if outcome.state is None or outcome.database is None:
                # Unreachable for a well-formed child answer; a child is untrusted input.
                failure = failure or SideBuildError("a built side has no index")
                continue
            opened[side] = TreeKnowledge(
                wire=ReviewKnowledgeSide(
                    side=side,
                    state="available",
                    tree=trees[side],
                    index_state=outcome.state,
                    problems=outcome.problems,
                ),
                database=outcome.database,
            )
        elif outcome.kind == "unavailable":
            opened[side] = TreeKnowledge(
                wire=ReviewKnowledgeSide(
                    side=side,
                    state="unavailable-history",
                    tree=trees[side],
                    detail=f"the memory tree {trees[side]} cannot be indexed: {outcome.detail}",
                ),
                database=None,
            )
        elif failure is None:
            # The first failure in SIDES order is the one the read reports; the other side's own
            # outcome is discarded rather than allowed to replace it.
            failure = SideBuildError(outcome.detail)
    if failure is not None:
        raise failure
    return opened
