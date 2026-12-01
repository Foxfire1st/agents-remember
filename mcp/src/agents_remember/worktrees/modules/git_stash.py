"""Stash entries named by their commit on the stack every worktree of a repository shares.

All worktrees of one repository share one ``refs/stash``. Another worktree can push, pop
or drop between any two git calls, so neither the top of the stack nor a position
(``stash@{n}``) identifies an entry. The helpers here name an entry by its commit and
read its position again at the moment they act on it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.git_command import run_git

_OBJECT_ID = re.compile(r"\b[0-9a-f]{40}(?:[0-9a-f]{24})?\b")


class StashStackError(RuntimeError):
    """Git could not read or change the shared stash stack; its own words are kept."""


@dataclass(frozen=True)
class StashEntry:
    """One stash entry: its position when listed, its commit and its reflog subject."""

    ref: str
    commit: str
    subject: str


def list_stash_entries(repo: Path) -> tuple[StashEntry, ...]:
    """The stash stack as it stands now, newest first."""

    listed = run_git(repo, ["stash", "list", "--format=%gd%x00%H%x00%gs"])
    if listed.returncode != 0:
        raise StashStackError(listed.stderr.strip() or "could not list the stash stack")
    entries: list[StashEntry] = []
    for line in listed.stdout.splitlines():
        cells = line.split("\0")
        if len(cells) == 3:
            entries.append(StashEntry(ref=cells[0], commit=cells[1], subject=cells[2]))
    return tuple(entries)


def stash_commit_ids(repo: Path) -> frozenset[str]:
    """The commits of every entry on the stack now."""

    return frozenset(entry.commit for entry in list_stash_entries(repo))


def find_stash_entry(repo: Path, commit: str) -> StashEntry | None:
    """The entry whose commit is ``commit``, at its current position, or ``None``."""

    return next((entry for entry in list_stash_entries(repo) if entry.commit == commit), None)


def drop_stash_commit(repo: Path, commit: str) -> bool:
    """Drop the entry whose commit is ``commit``, never another; ``False`` when it is absent.

    Git drops by position only, and one ``git stash drop`` reads the position and later
    deletes "entry n" as two steps; another worktree's drop between them makes git delete
    nothing, or the next entry, while it still names this commit as dropped. Drops made
    through this helper therefore run one at a time per repository, under a lock in the
    common git directory, so two of them never interleave.

    Movers that do not take the lock (the repository's gate hook, a person) are met by
    reading the stack again: a drop git refuses after the stack changed is tried again; an
    entry git dropped in place of this one (a push shifted the position) is stored back
    with its own subject; an entry still listed after git reported it dropped is dropped
    again. Each retry follows a change of the stack, so the loop ends when it stops
    moving. Not covered: such an outside mover deleting inside git's own drop.
    """

    with exclusive_file_lock(_stack_lock(repo), "the shared stash stack"):
        while True:
            stack = list_stash_entries(repo)
            entry = next((item for item in stack if item.commit == commit), None)
            if entry is None:
                return False
            if _drop_at(repo, entry, stack):
                return True


def _drop_at(repo: Path, entry: StashEntry, stack: tuple[StashEntry, ...]) -> bool:
    """One ``git stash drop`` at the entry's listed position; ``True`` once it is gone."""

    dropped = run_git(repo, ["stash", "drop", entry.ref])
    after = list_stash_entries(repo)
    if dropped.returncode != 0:
        if after != stack:
            return False
        raise StashStackError(
            dropped.stderr.strip() or dropped.stdout.strip() or "git stash drop failed"
        )
    named = _OBJECT_ID.findall(dropped.stdout)
    gone = named[-1] if named else entry.commit
    if gone != entry.commit:
        _store_back(repo, gone)
        return False
    if all(item.commit != entry.commit for item in after):
        return True
    if after == stack:
        raise StashStackError(
            f"git stash drop reported stash entry {entry.commit} dropped, but the stash "
            "stack did not change"
        )
    return False


def _stack_lock(repo: Path) -> Path:
    """The lock resource for one repository's stash stack, in its common git directory."""

    common = run_git(repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
    if common.returncode != 0:
        raise StashStackError(common.stderr.strip() or "could not find the common git directory")
    return Path(common.stdout.strip()) / "agents-remember-stash"


def _store_back(repo: Path, commit: str) -> None:
    """Put an entry dropped by a moved position back on the stack under its own subject."""

    subject = run_git(repo, ["log", "-1", "--format=%s", commit])
    stored = run_git(
        repo,
        ["stash", "store", "--message", subject.stdout.strip() or "stash", commit],
    )
    if subject.returncode != 0 or stored.returncode != 0:
        raise StashStackError(
            f"the stash stack moved during a drop and entry {commit} was dropped instead of "
            f"the intended one; storing it back failed ({stored.stderr.strip()}). Recover it "
            f"with: git stash store {commit}"
        )
