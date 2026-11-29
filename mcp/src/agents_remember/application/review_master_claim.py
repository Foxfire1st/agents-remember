"""The master one review open serves, as the knowledge-index cache records its working set.

The cache's working-set budget is counted per master: both sides of every leaf review of one
master are that master's working set, and a tree two masters read is one shared file. A master is
identified by its repository and its sprint name -- the two levels of ``tasks/<repo>/<master>`` --
because one coordination root holds several repositories and two of them may use one sprint name.

A review open states its task context -- the master's task root -- so it knows the master and the
path of the master's own document. The cache keeps that claim beside each index it serves, and
re-derives each master's state from that document whenever a pass plans
(:func:`~agents_remember.memory.knowledge_index.attribution.current`), so a master that completes
after its indexes were cached is reclaimed first instead of keeping a guarantee it no longer needs.

A master document that cannot be read or parsed is not proof of retirement: the claim stays active,
because reclaiming a live master's files below its guarantee is the failure this state must not
cause. The operation is total for the same reason: a review open must not fail because a cache hint
could not be resolved.
"""

from __future__ import annotations

from agents_remember.memory.knowledge_index import MasterClaim
from agents_remember.memory.knowledge_index.attribution import current
from agents_remember.worktrees.worktree_contract import WorktreeContract

__all__ = ["master_claim"]


def master_claim(contract: WorktreeContract) -> MasterClaim:
    """The master named by the review's task root and its state as its own document reads now."""

    return current(
        MasterClaim(
            name=contract.task_root.name,
            repository=contract.task_root.parent.name,
            document=(contract.task_root / "task.json").as_posix(),
        )
    )
