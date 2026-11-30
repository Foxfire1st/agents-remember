"""The isolation stash a stopped commit-check hook run left behind.

The repository's gate isolates staged content with ``git stash push --keep-index``.
Where the run stops before the gate gives that entry back, the check takes it back,
but only an entry this run provably created. The stash stack is shared by every
worktree of the repository, so its top can be another worktree's gate entry with
the same message.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from agents_remember.kernel.git_command import run_git
from agents_remember.worktrees.modules.git_stash import (
    StashEntry,
    StashStackError,
    drop_stash_commit,
    list_stash_entries,
    stash_commit_ids,
)

#: A stash entry this runner's hook run left behind is recognised by it: the
#: gate isolates staged content with ``git stash push --keep-index``, whose
#: message ends here (``.githooks/_gate.sh`` ``STASH_MESSAGE``).
GATE_STASH_MESSAGE_SUFFIX = "gate: staged-content isolation"

#: The digest ``worktree_blob_map`` gives a tracked path git cannot hash.
UNHASHABLE_BLOB = "<unhashable>"


@dataclass(frozen=True)
class IsolationLeftover:
    """A stash entry the recovery leaves on the stack, and whether it was applied back.

    ``applied`` is true only for this run's own entry whose apply succeeded and whose
    drop failed: the work is back in the worktree and only the entry remains, so it
    must not be applied again.
    """

    commit: str
    applied: bool = False


@dataclass(frozen=True)
class StashBaseline:
    """The stash stack and head one hook run started from."""

    head: str
    entries: frozenset[str]


@dataclass(frozen=True)
class RunStart:
    """The worktree one hook run started from: what its gate's entry must hold."""

    index_tree: str
    blobs: Mapping[str, str]
    unmerged: Sequence[str]


def stash_baseline(repo: Path) -> StashBaseline:
    """Read the head and the stash stack before the hook runs."""

    head = run_git(repo, ["rev-parse", "--verify", "--quiet", "HEAD"])
    try:
        entries = stash_commit_ids(repo)
    except StashStackError:
        entries = frozenset()
    return StashBaseline(
        head=head.stdout.strip() if head.returncode == 0 else "",
        entries=entries,
    )


def recover_isolation_stash(
    repo: Path, baseline: StashBaseline, start: RunStart
) -> IsolationLeftover | None:
    """Take back the one gate entry this run provably created; name anything else.

    Answers the entry left on the stack, or ``None`` when this run's entry was taken
    back or the run left none. Where no entry is proven, it names a new gate entry
    first, else any entry new since the run started.
    An entry is this run's when it was not on the stack before the run, carries the
    gate's message, has the run's head as first parent, the run's index tree as its
    index parent, and the run's tracked worktree bytes as its tree. A gate entry the
    run cannot prove its own -- another worktree's, or one its hook changed bytes
    before taking -- is named and left alone. Taking back applies the entry by its
    commit and drops that commit, never the top. Where the apply succeeds and the drop
    fails, the entry is answered as applied, so it is not applied twice. Where the apply
    fails and leaves
    newly unmerged index entries, those are reset to the HEAD version (worktree
    files untouched) so the caller's index restore can run; the entry is still named.

    Not covered: another run whose start holds exactly the same head, index and bytes;
    its entry is byte-identical to this run's.
    """

    try:
        new = [e for e in list_stash_entries(repo) if e.commit not in baseline.entries]
    except StashStackError as error:
        return IsolationLeftover(f"the stash stack ({error})")
    gate = [entry for entry in new if entry.subject.endswith(GATE_STASH_MESSAGE_SUFFIX)]
    own = [entry for entry in gate if _holds_run_start(repo, entry, baseline, start)]
    if len(own) == 1:
        return _take_back(repo, own[0], start)
    return _unproven(gate, new)


def _unproven(gate: list[StashEntry], new: list[StashEntry]) -> IsolationLeftover | None:
    """The entry a run that proved none of its own names: a new gate entry first."""

    named = gate or new
    return IsolationLeftover(named[0].commit) if named else None


def _take_back(repo: Path, entry: StashEntry, start: RunStart) -> IsolationLeftover | None:
    """Apply this run's entry by its commit and drop that commit; name it where that fails."""

    applied = run_git(repo, ["stash", "apply", "--quiet", entry.commit])
    if applied.returncode == 0:
        try:
            drop_stash_commit(repo, entry.commit)
        except StashStackError:
            return IsolationLeftover(entry.commit, applied=True)
        return None
    newly_unmerged = [path for path in _unmerged(repo) if path not in set(start.unmerged)]
    if newly_unmerged:
        run_git(repo, ["reset", "--quiet", "--", *newly_unmerged])
    return IsolationLeftover(entry.commit)


def _holds_run_start(
    repo: Path, entry: StashEntry, baseline: StashBaseline, start: RunStart
) -> bool:
    """Whether one stash entry holds exactly the head, index and bytes this run began with."""

    if _rev(repo, f"{entry.commit}^1") != baseline.head:
        return False
    if _rev(repo, f"{entry.commit}^2^{{tree}}") != start.index_tree:
        return False
    held = _regular_file_blobs(repo, entry.commit)
    if held is None:
        return False
    files, links = held
    started = {
        path: blob
        for path, blob in start.blobs.items()
        if blob != UNHASHABLE_BLOB and path not in links
    }
    return files == started


def _regular_file_blobs(repo: Path, commit: str) -> tuple[dict[str, str], set[str]] | None:
    """The entry tree's regular-file blobs, and its symlink paths, which hash differently."""

    listed = run_git(repo, ["ls-tree", "-r", "-z", f"{commit}^{{tree}}"])
    if listed.returncode != 0:
        return None
    files: dict[str, str] = {}
    links: set[str] = set()
    for record in listed.stdout.split("\0"):
        meta, _, path = record.partition("\t")
        cells = meta.split()
        if len(cells) != 3 or cells[1] != "blob":
            continue
        if cells[0] == "120000":
            links.add(path)
        else:
            files[path] = cells[2]
    return files, links


def _rev(repo: Path, revision: str) -> str:
    resolved = run_git(repo, ["rev-parse", "--verify", "--quiet", revision])
    return resolved.stdout.strip() if resolved.returncode == 0 else ""


def _unmerged(repo: Path) -> list[str]:
    listed = run_git(repo, ["diff", "--name-only", "--diff-filter=U", "-z"])
    return [path for path in listed.stdout.split("\0") if path] if listed.returncode == 0 else []
