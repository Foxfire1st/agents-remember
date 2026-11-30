"""Two worktrees of one repository each park and take back their own stash.

Every worktree of a repository shares one ``refs/stash``. Two syncs that park in the
same second can each read the other's entry as their own, and a commit check's
isolation recovery can take the other worktree's gate entry from the top of the
shared stack. Each test builds two worktrees of one throwaway repository and makes
the other worktree act inside the window between one worktree's push and its read.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import pytest
from agents_remember.kernel.git_command import run_git
from agents_remember.worktrees.modules import commit_check_isolation_stash, git_stash
from agents_remember.worktrees.modules.landing_commit_check import (
    LandingCommitCheckRefusal,
    run_landing_commit_check,
)
from agents_remember.worktrees.sync_transaction_authority import restore_parked_wip
from agents_remember.worktrees.sync_transaction_git import _stash as stash_module
from agents_remember.worktrees.sync_transaction_git import (
    apply_parked_wip,
    park_worktree_wip,
)
from agents_remember.worktrees.sync_transaction_recovery import _precheck_cancel_sides
from agents_remember.worktrees.sync_transaction_state import (
    SyncOperationRecord,
    SyncOperationStore,
    SyncSideRecord,
)

_GATE_MESSAGE = "agents-remember fast gate: staged-content isolation"


def _git(cwd: Path, *args: str) -> str:
    result = run_git(cwd, list(args))
    assert result.returncode == 0, (args, result.stderr)
    return result.stdout.strip()


def _repository_with_two_worktrees(root: Path) -> tuple[Path, Path, Path]:
    repo = root / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "stash-ownership@example.invalid")
    _git(repo, "config", "user.name", "Stash Ownership Tests")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    (repo / "notes.txt").write_text("notes\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    first, second = root / "leaf-a", root / "leaf-b"
    _git(repo, "worktree", "add", "-q", "-b", "ar/leaf-a", str(first))
    _git(repo, "worktree", "add", "-q", "-b", "ar/leaf-b", str(second))
    return repo, first, second


def _park_message(leaf: str) -> str:
    """The message a sync parks with: its side, its task and its contract address."""

    return (
        f"agents-remember worktree_sync parked memory WIP for TASK-{leaf} "
        f"(/coordination/{leaf}/series-contract.md)"
    )


def _memory_side(repo: Path, worktree: Path, branch: str) -> SyncSideRecord:
    head = _git(worktree, "rev-parse", "HEAD")
    refs = f"refs/agents-remember/sync/{branch.replace('/', '-')}/memory"
    return SyncSideRecord(
        side="memory",
        repository=repo.as_posix(),
        worktree=worktree.as_posix(),
        sourceBranch="main",
        workBranch=branch,
        sourceCommit=head,
        preSyncHead=head,
        baseCommit=head,
        backupRef=f"{refs}/pre-sync",
        sourceBackupRef=f"{refs}/source",
        baseBackupRef=f"{refs}/base",
        plan="merge",
    )


def _dirty(worktree: Path, name: str, body: str) -> None:
    (worktree / name).write_text(body, encoding="utf-8")
    (worktree / "base.txt").write_text(f"base\n{body}", encoding="utf-8")


def _stash_commits(repo: Path) -> list[str]:
    listed = _git(repo, "stash", "list", "--format=%H")
    return listed.splitlines() if listed else []


def _push_lands_inside_the_window(
    worktree: Path, other: Callable[[], str]
) -> tuple[Callable[[Path, list[str]], subprocess.CompletedProcess[str]], list[str]]:
    """A ``run_git`` that runs ``other`` right after ``worktree``'s own stash push."""

    real = stash_module.run_git
    landed: list[str] = []

    def run(cwd: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
        answer = real(cwd, args)
        if args[:2] == ["stash", "push"] and Path(cwd) == worktree and not landed:
            landed.append(other())
        return answer

    return run, landed


def test_two_parks_interleaved_each_record_and_restore_their_own_work(tmp_path: Path) -> None:
    """The other worktree's push lands between this push and its read."""

    repo, first, second = _repository_with_two_worktrees(tmp_path)
    side_a = _memory_side(repo, first, "ar/leaf-a")
    side_b = _memory_side(repo, second, "ar/leaf-b")
    _dirty(first, "a.txt", "work of leaf a\n")
    _dirty(second, "b.txt", "work of leaf b\n")

    run, landed = _push_lands_inside_the_window(
        first, lambda: park_worktree_wip(side_b, message=_park_message("b"))
    )
    with mock.patch.object(stash_module, "run_git", side_effect=run):
        stash_a = park_worktree_wip(side_a, message=_park_message("a"))
    stash_b = landed[0]

    assert stash_a != stash_b, "leaf a recorded leaf b's stash as its own"
    assert _git(repo, "log", "-1", "--format=%s", stash_a).endswith(_park_message("a"))
    assert _git(repo, "log", "-1", "--format=%s", stash_b).endswith(_park_message("b"))
    for side, stash, own, foreign in (
        (side_a, stash_a, "a.txt", "b.txt"),
        (side_b, stash_b, "b.txt", "a.txt"),
    ):
        worktree = Path(side.worktree)
        assert apply_parked_wip(side.model_copy(update={"wipStash": stash})) == ("applied", ())
        assert (worktree / own).read_text(encoding="utf-8").startswith("work of leaf")
        assert not (worktree / foreign).exists()
        parked = (worktree / own).read_text(encoding="utf-8")
        assert (worktree / "base.txt").read_text(encoding="utf-8") == f"base\n{parked}"


def _record(side: SyncSideRecord, leaf: str) -> SyncOperationRecord:
    return SyncOperationRecord(
        generation=1,
        contractPath=f"/coordination/{leaf}/series-contract.md",
        taskId=f"TASK-{leaf}",
        contractKind="leaf",
        codeBaseFrom=side.preSyncHead,
        memoryBaseFrom=side.preSyncHead,
        phase="running-memory",
        code=side.model_copy(update={"side": "code", "plan": "already-current"}),
        memory=side,
        createdAt="2026-11-30T00:00:00+00:00",
        updatedAt="2026-11-30T00:00:00+00:00",
    )


def test_a_restore_whose_recorded_stash_is_not_its_own_refuses_and_changes_nothing(
    tmp_path: Path,
) -> None:
    """A journal naming the other sync's stash refuses naming both and keeps both."""

    repo, first, second = _repository_with_two_worktrees(tmp_path)
    side_a = _memory_side(repo, first, "ar/leaf-a")
    side_b = _memory_side(repo, second, "ar/leaf-b")
    _dirty(first, "a.txt", "work of leaf a\n")
    _dirty(second, "b.txt", "work of leaf b\n")
    stash_a = park_worktree_wip(side_a, message=_park_message("a"))
    stash_b = park_worktree_wip(side_b, message=_park_message("b"))
    swapped = side_a.model_copy(update={"wipState": "parked", "wipStash": stash_b})
    record = _record(swapped, "a")
    store = SyncOperationStore(tmp_path / "enclosure")
    stack = _stash_commits(repo)

    with pytest.raises(stash_module.SyncParkedStashOwnershipError) as refused:
        restore_parked_wip(store, record, "memory", swapped)
    with pytest.raises(stash_module.SyncParkedStashOwnershipError):
        _precheck_cancel_sides(record)

    assert stash_b in str(refused.value)
    assert stash_a in str(refused.value)
    assert _stash_commits(repo) == stack
    assert _git(first, "status", "--porcelain") == ""
    assert store.read() is None


def _gate_hook(repo: Path, meeting: Path, runs: int = 2) -> None:
    """A gate that isolates staged content, then stops with its entry still on the stack.

    Each run waits until ``runs`` gates have pushed, so parallel recoveries see every
    gate entry with the same message on the shared stack.
    """

    hooks = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "hooks"
    hook = hooks / "pre-commit"
    hook.write_text(
        "#!/bin/sh\n"
        f'git stash push --quiet --keep-index --include-untracked -m "{_GATE_MESSAGE}" || exit 2\n'
        f'touch "{meeting}/$(basename "$PWD")"\n'
        f'while [ "$(ls "{meeting}" | wc -l)" -lt {runs} ]; do sleep 0.05; done\n'
        "exit 1\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)


def _staged_and_unstaged(worktree: Path, leaf: str) -> str:
    (worktree / "base.txt").write_text(f"staged by {leaf}\n", encoding="utf-8")
    _git(worktree, "add", "base.txt")
    tree = _git(worktree, "write-tree")
    (worktree / "notes.txt").write_text(f"unstaged by {leaf}\n", encoding="utf-8")
    (worktree / f"{leaf}.txt").write_text(f"untracked by {leaf}\n", encoding="utf-8")
    return tree


def test_two_commit_check_recoveries_in_parallel_each_take_back_their_own_entry(
    tmp_path: Path,
) -> None:
    """Each recovery takes back its own gate entry, never the shared top."""

    repo, first, second = _repository_with_two_worktrees(tmp_path)
    meeting = tmp_path / "meeting"
    meeting.mkdir()
    _gate_hook(repo, meeting)
    trees = {
        worktree: _staged_and_unstaged(worktree, leaf)
        for worktree, leaf in ((first, "leaf-a"), (second, "leaf-b"))
    }

    def check(worktree: Path) -> BaseException | None:
        try:
            run_landing_commit_check(
                worktree,
                tree=trees[worktree],
                timeout_s=60,
                log_path=tmp_path / f"{worktree.name}.log",
            )
        except LandingCommitCheckRefusal as error:
            return error
        return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = dict(zip((first, second), pool.map(check, (first, second)), strict=True))

    for worktree, leaf in ((first, "leaf-a"), (second, "leaf-b")):
        refusal = outcomes[worktree]
        assert isinstance(refusal, LandingCommitCheckRefusal), refusal
        assert refusal.reason == "changed", str(refusal)
        assert (worktree / "base.txt").read_text(encoding="utf-8") == f"staged by {leaf}\n"
        assert (worktree / "notes.txt").read_text(encoding="utf-8") == f"unstaged by {leaf}\n"
        assert (worktree / f"{leaf}.txt").read_text(encoding="utf-8") == f"untracked by {leaf}\n"
        assert _git(worktree, "write-tree") == trees[worktree]
    assert not (first / "leaf-b.txt").exists()
    assert not (second / "leaf-a.txt").exists()
    assert _stash_commits(repo) == []


def _stash_entry(worktree: Path, name: str) -> str:
    (worktree / name).write_text(f"{name}\n", encoding="utf-8")
    _git(worktree, "stash", "push", "--quiet", "--include-untracked", "-m", name)
    return _git(worktree, "rev-parse", "refs/stash")


@pytest.mark.parametrize("move", ["drop-above", "push"])
def test_a_drop_by_commit_survives_the_stack_moving_before_the_drop(
    tmp_path: Path, move: str
) -> None:
    """Another worktree drops or pushes between the position read and ``git stash drop``.

    A drop above the entry leaves its read position out of range; a push shifts the
    position onto another entry. Either way only the named entry goes.
    """

    repo, first, second = _repository_with_two_worktrees(tmp_path)
    own = _stash_entry(first, "own.txt")
    above = _stash_entry(second, "above.txt")
    real = git_stash.run_git
    moved: list[str] = []

    def run(cwd: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["stash", "drop"] and not moved:
            if move == "drop-above":
                _git(second, "stash", "drop", "--quiet", "stash@{0}")
                moved.append(above)
            else:
                moved.append(_stash_entry(second, "pushed.txt"))
        return real(cwd, args)

    with mock.patch.object(git_stash, "run_git", side_effect=run):
        assert git_stash.drop_stash_commit(first, own) is True

    expected = [] if move == "drop-above" else [moved[0], above]
    assert sorted(_stash_commits(repo)) == sorted(expected)


def test_an_applied_entry_whose_drop_fails_is_named_as_applied_not_left_alone(
    tmp_path: Path,
) -> None:
    """The refusal says the work is back and the entry must not be applied again."""

    repo, first, _second = _repository_with_two_worktrees(tmp_path)
    meeting = tmp_path / "meeting"
    meeting.mkdir()
    _gate_hook(repo, meeting, runs=1)
    tree = _staged_and_unstaged(first, "leaf-a")
    failed = git_stash.StashStackError("cannot lock ref 'refs/stash'")

    with (
        mock.patch.object(commit_check_isolation_stash, "drop_stash_commit", side_effect=failed),
        pytest.raises(LandingCommitCheckRefusal) as refused,
    ):
        run_landing_commit_check(first, tree=tree, timeout_s=60, log_path=tmp_path / "a.log")

    entry = _stash_commits(repo)
    assert refused.value.reason == "stash-undropped"
    assert refused.value.step == entry[0]
    text = str(refused.value)
    assert "applied it back" in text and "do not apply it again" in text
    assert "could not prove" not in text
    assert (first / "notes.txt").read_text(encoding="utf-8") == "unstaged by leaf-a\n"
    assert (first / "leaf-a.txt").read_text(encoding="utf-8") == "untracked by leaf-a\n"
