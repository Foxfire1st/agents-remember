"""Real-Git regression tests for B4a-e sync Git hygiene and crash recovery."""

from __future__ import annotations

import hashlib
import json
import stat
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from agents_remember.application.worktree_services import build_default_worktree_services
from agents_remember.worktrees.services import bind_worktree_services, reset_worktree_services
from agents_remember.worktrees.sync_transaction_git import (
    cancelled_wip_restored,
    exact_created_head,
    stashed_parked_paths,
    worktree_dirty_paths,
)
from agents_remember.worktrees.sync_transaction_state import (
    SyncOperationRecord,
    SyncOperationStore,
    sync_side_base_ref,
    sync_side_refs,
)
from agents_remember.worktrees.worktree_contract import load_contract, write_contract
from test_worktree_sync import SyncFixture, commit_file, git


@pytest.fixture(autouse=True)
def _bind_services() -> Iterator[None]:
    bind_worktree_services(build_default_worktree_services())
    try:
        yield
    finally:
        reset_worktree_services()


# ---- B4a: Rename source + destination preserved across park / restore / cancel ----


def test_b4a_dirty_rename_preserves_both_paths_across_park_restore_and_cancel(
    tmp_path: Path,
) -> None:
    """``git mv old.py new.py`` retains both source and destination in dirty/stash inventories."""

    fixture = SyncFixture(tmp_path)
    worktree = fixture.contract.code_worktree
    commit_file(worktree, "old.py", "def keep():\n    return 42")
    expected_bytes = (worktree / "old.py").read_bytes()
    commit_file(worktree, "README.md", "leaf readme")
    git(worktree, "mv", "old.py", "new.py")
    (worktree / "README.md").write_text("parked readme conflict\n", encoding="utf-8")

    commit_file(fixture.code_repo, "README.md", "official readme conflict")
    fixture.map_official_memory(git(fixture.code_repo, "rev-parse", "main"))
    pre_head = git(worktree, "rev-parse", "HEAD")
    pre_status = git(worktree, "status", "--porcelain", "-uall")

    stopped = fixture.sync()
    assert stopped.payload["state"] == "sync-resolution-required", stopped.payload
    store = SyncOperationStore(fixture.contract.worktree_group)
    rec = store.read()
    assert isinstance(rec, SyncOperationRecord)
    assert rec.code.wipStash
    # Both old.py and new.py are in stashed_parked_paths (--no-renames) and wipPaths!
    parked = stashed_parked_paths(rec.code)
    assert "old.py" in parked and "new.py" in parked, parked
    assert "old.py" in rec.code.wipPaths and "new.py" in rec.code.wipPaths, rec.code.wipPaths

    # Cancel restores pre-sync HEAD and exact staged rename partition (old.py absent, new.py present).
    cancelled = fixture.sync(resolution_action="cancel")
    assert cancelled.returncode == 0, cancelled.payload
    assert cancelled.payload["state"] == "sync-cancelled", cancelled.payload
    assert git(worktree, "rev-parse", "HEAD") == pre_head
    assert not (worktree / "old.py").exists()
    assert (worktree / "new.py").read_bytes() == expected_bytes
    assert git(worktree, "status", "--porcelain", "-uall") == pre_status
    assert set(worktree_dirty_paths(rec.code)) >= {"old.py", "new.py"}

    # Clean forward sync with unrelated official commit restores rename cleanly too.
    fixture_fwd = SyncFixture(tmp_path / "fwd")
    wt_fwd = fixture_fwd.contract.code_worktree
    commit_file(wt_fwd, "old.py", "VALUE = 1")
    expected_fwd = (wt_fwd / "old.py").read_bytes()
    git(wt_fwd, "mv", "old.py", "new.py")
    commit_file(fixture_fwd.code_repo, "unrelated.txt", "official")
    fixture_fwd.map_official_memory(git(fixture_fwd.code_repo, "rev-parse", "main"))

    synced = fixture_fwd.sync()
    assert synced.returncode == 0, synced.payload
    assert synced.payload["state"] == "synced", synced.payload
    assert not (wt_fwd / "old.py").exists()
    assert (wt_fwd / "new.py").read_bytes() == expected_fwd


# ---- B4b: CRLF + bare-CR byte preservation in save-first cancel diffs ----


def test_b4b_crlf_and_bare_cr_files_survive_save_first_cancel_byte_for_byte(
    tmp_path: Path,
) -> None:
    """``_save_unproven_side`` writes raw binary patches preserving CRLF and bare CR for git apply."""

    fixture = SyncFixture(tmp_path)
    worktree = fixture.contract.code_worktree
    (worktree / "staged_crlf.txt").write_bytes(b"line1\r\nline2\r\n")
    (worktree / "unstaged_cr.txt").write_bytes(b"alpha\rbeta\rgamma\r\n")
    git(worktree, "add", "staged_crlf.txt", "unstaged_cr.txt")
    git(worktree, "commit", "-q", "-m", "add crlf and bare-cr baselines")
    commit_file(worktree, "README.md", "leaf version\n")
    commit_file(fixture.code_repo, "README.md", "official version\n")
    fixture.map_official_memory(git(fixture.code_repo, "rev-parse", "main"))

    stopped = fixture.sync()
    assert stopped.payload["state"] == "sync-resolution-required", stopped.payload
    store = SyncOperationStore(fixture.contract.worktree_group)
    rec = store.read()
    assert isinstance(rec, SyncOperationRecord)

    # Create later work with BOTH CRLF (staged) and bare CR (unstaged).
    staged_bytes = b"line1\r\nline2-edited\r\nline3\r\n"
    unstaged_bytes = b"alpha\rbeta-edited\rgamma\r\n"
    (worktree / "staged_crlf.txt").write_bytes(staged_bytes)
    git(worktree, "add", "staged_crlf.txt")
    (worktree / "unstaged_cr.txt").write_bytes(unstaged_bytes)
    saved_head = git(worktree, "rev-parse", "HEAD")

    cancelled = fixture.sync(resolution_action="cancel")
    assert cancelled.returncode == 0, cancelled.payload
    assert cancelled.payload["state"] == "sync-cancelled", cancelled.payload

    saved_dir = (
        fixture.contract.worktree_group
        / "scratch"
        / f"sync-cancel-generation-{rec.generation}"
        / "code"
    )
    staged_patch_raw = (saved_dir / "staged.patch").read_bytes()
    unstaged_patch_raw = (saved_dir / "unstaged.patch").read_bytes()
    assert b"\r\n" in staged_patch_raw, "staged.patch must preserve raw CRLF bytes"
    assert b"beta-edited\rgamma" in unstaged_patch_raw, "unstaged.patch must preserve bare CR"

    # Verify manifest SHA-256 digests match raw bytes on disk AND clean git apply reproduces exact bytes.
    manifest = json.loads((saved_dir / "saved-state.json").read_bytes())
    for name, digest in manifest["files"]:
        assert hashlib.sha256(Path(name).read_bytes()).hexdigest() == digest

    replay = tmp_path / "replay"
    git(tmp_path, "clone", "--shared", "--quiet", fixture.code_repo.as_posix(), replay.as_posix())
    git(replay, "checkout", "--quiet", "--detach", saved_head)
    git(replay, "apply", "--index", (saved_dir / "staged.patch").as_posix())
    git(replay, "apply", (saved_dir / "unstaged.patch").as_posix())
    assert (replay / "staged_crlf.txt").read_bytes() == staged_bytes
    assert (replay / "unstaged_cr.txt").read_bytes() == unstaged_bytes


# ---- B4c: merge.ff=only, merge.ff=false, merge.commit=no immunity & exact_created_head ----


def test_b4c_user_merge_configs_do_not_break_ff_or_merge_sync_and_exact_head_enforces_plan(
    tmp_path: Path,
) -> None:
    """merge.ff=false on FF, merge.ff=only + merge.commit=no on merge, and plan-strict exact_created_head."""

    # 1. Fast-forward under merge.ff=false (even when the FF source tip is itself a merge commit!).
    fixture_ff = SyncFixture(tmp_path / "ff-under-no-ff")
    wt_ff = fixture_ff.contract.code_worktree
    git(wt_ff, "config", "merge.ff", "false")
    git(fixture_ff.code_repo, "checkout", "-q", "-b", "topic")
    commit_file(fixture_ff.code_repo, "topic.txt", "topic\n")
    git(fixture_ff.code_repo, "checkout", "-q", "main")
    commit_file(fixture_ff.code_repo, "main_side.txt", "main\n")
    git(fixture_ff.code_repo, "merge", "--no-ff", "--no-edit", "topic")
    merge_source_tip = git(fixture_ff.code_repo, "rev-parse", "main")
    assert (
        len(git(fixture_ff.code_repo, "rev-list", "--parents", "-n", "1", merge_source_tip).split())
        == 3
    )
    fixture_ff.map_official_memory(merge_source_tip)

    synced_ff = fixture_ff.sync()
    assert synced_ff.returncode == 0, synced_ff.payload
    assert synced_ff.payload["state"] == "synced", synced_ff.payload
    assert git(wt_ff, "rev-parse", "HEAD") == merge_source_tip

    rec_ff = SyncOperationStore(fixture_ff.contract.worktree_group).read()
    assert isinstance(rec_ff, SyncOperationRecord)
    assert rec_ff.code.plan == "fast-forward"
    assert exact_created_head(rec_ff.code, merge_source_tip) is True
    # Plan mismatch: the exact same FF head MUST be rejected if plan were "merge"!
    assert (
        exact_created_head(rec_ff.code.model_copy(update={"plan": "merge"}), merge_source_tip)
        is False
    )

    # 2. Diverged merge under merge.ff=only AND merge.commit=no (automatic code merge commits cleanly).
    fixture_m = SyncFixture(tmp_path / "merge-under-ff-only-no-commit")
    wt_m = fixture_m.contract.code_worktree
    commit_file(wt_m, "leaf_only.txt", "leaf\n")
    pre_m = git(wt_m, "rev-parse", "HEAD")
    commit_file(fixture_m.code_repo, "official_only.txt", "official\n")
    tip_m = git(fixture_m.code_repo, "rev-parse", "main")
    fixture_m.map_official_memory(tip_m)
    git(wt_m, "config", "merge.ff", "only")
    git(wt_m, "config", "merge.commit", "no")

    synced_m = fixture_m.sync()
    assert synced_m.returncode == 0, synced_m.payload
    assert synced_m.payload["state"] == "synced", synced_m.payload
    head_m = git(wt_m, "rev-parse", "HEAD")
    parents_m = git(wt_m, "rev-list", "--parents", "-n", "1", head_m).split()[1:]
    assert parents_m == [pre_m, tip_m]

    rec_m = SyncOperationStore(fixture_m.contract.worktree_group).read()
    assert isinstance(rec_m, SyncOperationRecord)
    assert rec_m.code.plan == "merge"
    assert exact_created_head(rec_m.code, head_m) is True
    # Plan mismatch: a 2-parent merge commit MUST be rejected if plan were "fast-forward"!
    assert (
        exact_created_head(rec_m.code.model_copy(update={"plan": "fast-forward"}), head_m) is False
    )


# ---- B4d: Post-write_contract & partial-pin crash recovery ----


def test_b4d_post_write_contract_crash_recovers_ff_skip_generation_and_undoes_contract(
    tmp_path: Path,
) -> None:
    """Ref recovery recovers proven plan, skip-memory, non-colliding generation, and contract undo."""

    fixture = SyncFixture(tmp_path)
    code_wt = fixture.contract.code_worktree
    mem_wt = fixture.contract.memory_worktree
    assert mem_wt is not None
    before_contract = load_contract(fixture.contract.contract_path)
    pre_code = git(code_wt, "rev-parse", "HEAD")
    pre_mem = git(mem_wt, "rev-parse", "HEAD")

    # Code can fast-forward; memory diverges and will be skipped with skip-memory.
    commit_file(fixture.code_repo, "ff_only.txt", "ff advance\n")
    code_tip = git(fixture.code_repo, "rev-parse", "main")
    commit_file(mem_wt, "leaf-note.md", "# leaf\n")
    pre_mem = git(mem_wt, "rev-parse", "HEAD")
    fixture.map_official_memory(code_tip)

    # Seed an earlier scratch/sync-cancel-generation-1 directory so recovery MUST NOT collide at gen 1!
    prior_scratch = (
        fixture.contract.worktree_group / "scratch" / "sync-cancel-generation-1" / "code"
    )
    prior_scratch.mkdir(parents=True, exist_ok=True)
    (prior_scratch / "sentinel.txt").write_text("prior generation\n", encoding="utf-8")

    # Run a clean sync with skip-memory, then simulate crash right AFTER write_contract
    # (before terminal cleanup): restore pinned refs and delete sync-operation.json.
    synced = fixture.sync(memory_sync_choice="skip-memory")
    assert synced.returncode == 0, synced.payload
    store = SyncOperationStore(fixture.contract.worktree_group)
    rec = store.read()
    assert isinstance(rec, SyncOperationRecord)
    assert rec.code.plan == "fast-forward"
    assert rec.memory is not None and rec.memory.plan == "skip"
    after_write = load_contract(fixture.contract.contract_path)
    assert after_write.code_base_commit == code_tip
    assert after_write.memory_base_commit == before_contract.memory_base_commit
    assert len(after_write.sync_log) == 1

    # Recreate pinned authority refs and unlink sync-operation.json to simulate post-write_contract crash.
    for side in (rec.code, rec.memory):
        repo = Path(side.repository)
        git(repo, "update-ref", side.baseBackupRef, side.baseCommit)
        git(repo, "update-ref", side.backupRef, side.preSyncHead)
        git(repo, "update-ref", side.sourceBackupRef, side.sourceCommit)
    store.path.unlink()

    cancelled = fixture.sync(resolution_action="cancel")
    assert cancelled.returncode == 0, cancelled.payload
    assert cancelled.payload["state"] == "sync-cancelled", cancelled.payload
    assert git(code_wt, "rev-parse", "HEAD") == pre_code
    assert git(mem_wt, "rev-parse", "HEAD") == pre_mem
    restored_contract = load_contract(fixture.contract.contract_path)
    assert restored_contract.code_base_commit == before_contract.code_base_commit
    assert restored_contract.memory_base_commit == before_contract.memory_base_commit
    assert restored_contract.sync_log == before_contract.sync_log
    recovered_rec = store.read()
    assert isinstance(recovered_rec, SyncOperationRecord)
    assert recovered_rec.generation >= 2, "must not collide with prior sync-cancel-generation-1"
    assert recovered_rec.code.plan == "fast-forward"
    assert recovered_rec.memory is not None and recovered_rec.memory.plan == "skip"
    assert (prior_scratch / "sentinel.txt").read_text(encoding="utf-8") == "prior generation\n"


def test_b4d_indeterminate_contract_finalization_refuses_destructive_recovery(
    tmp_path: Path,
) -> None:
    """When contract bases moved without an owned sync_log tail, ref recovery refuses without mutating."""

    fixture = SyncFixture(tmp_path)
    code_wt = fixture.contract.code_worktree
    commit_file(fixture.code_repo, "ff_only.txt", "ff advance\n")
    code_tip = git(fixture.code_repo, "rev-parse", "main")
    fixture.map_official_memory(code_tip)
    synced = fixture.sync()
    assert synced.returncode == 0, synced.payload
    store = SyncOperationStore(fixture.contract.worktree_group)
    rec = store.read()
    assert isinstance(rec, SyncOperationRecord)
    assert rec.memory is not None

    # Tamper sync_log so ownership of moved contract bases is indeterminate.
    tampered = replace(load_contract(fixture.contract.contract_path), sync_log=())
    write_contract(tampered.contract_path, tampered)
    for side in (rec.code, rec.memory):
        repo = Path(side.repository)
        git(repo, "update-ref", side.baseBackupRef, side.baseCommit)
        git(repo, "update-ref", side.backupRef, side.preSyncHead)
        git(repo, "update-ref", side.sourceBackupRef, side.sourceCommit)
    store.path.unlink()
    head_before = git(code_wt, "rev-parse", "HEAD")

    refused = fixture.sync(resolution_action="cancel")
    assert refused.returncode == 2
    assert refused.payload["state"] == "sync-cancel-manual-repair-required", refused.payload
    assert git(code_wt, "rev-parse", "HEAD") == head_before
    assert not store.path.exists(), "refused recovery must not write a cancelling journal"


def test_b4d_partial_pin_recovery_preserves_orphaned_wip_and_saves_later_work_before_abort(
    tmp_path: Path,
) -> None:
    """Partial-authority cancel adopts orphaned parked WIP and saves later_work before merge --abort."""

    fixture = SyncFixture(tmp_path)
    code_wt = fixture.contract.code_worktree
    commit_file(code_wt, "README.md", "leaf conflict\n")
    commit_file(code_wt, "parked.txt", "baseline parked\n")
    pre_code = git(code_wt, "rev-parse", "HEAD")
    (code_wt / "parked.txt").write_text("my precious parked WIP\n", encoding="utf-8")
    commit_file(fixture.code_repo, "README.md", "official conflict\n")
    code_tip = git(fixture.code_repo, "rev-parse", "main")
    fixture.map_official_memory(code_tip)

    stopped = fixture.sync()
    assert stopped.payload["state"] == "sync-resolution-required", stopped.payload
    store = SyncOperationStore(fixture.contract.worktree_group)
    rec = store.read()
    assert isinstance(rec, SyncOperationRecord)
    assert rec.code.wipStash

    # Add later owner work during the conflict stop.
    (code_wt / "later-owner.txt").write_text("must survive partial-pin cancel\n", encoding="utf-8")
    (code_wt / "README.md").write_text("owner edited conflict\n", encoding="utf-8")

    # Simulate partial-pin crash: delete journal AND drop one memory pin so memory authority is incomplete
    # while code authority refs are complete!
    store.path.unlink()
    assert rec.memory is not None
    mem_backup, _mem_source = sync_side_refs(fixture.contract.contract_path, "memory")
    git(fixture.memory_repo, "update-ref", "-d", mem_backup)
    # Also ensure memory base ref still exists so memory reads as incomplete (not absent).
    mem_base_ref = sync_side_base_ref(fixture.contract.contract_path, "memory")
    assert git(fixture.memory_repo, "rev-parse", "--verify", mem_base_ref)

    recovered = fixture.sync(resolution_action="cancel")
    assert recovered.returncode == 2
    assert recovered.payload["state"] == "sync-cancel-manual-repair-required", recovered.payload
    summary = str(recovered.payload["summary"])
    assert "code" in summary and "saved before rollback" in summary

    # Code side restored pre-sync HEAD + exact parked WIP + stash dropped + later_work saved durably!
    assert git(code_wt, "rev-parse", "HEAD") == pre_code
    assert (code_wt / "parked.txt").read_text(encoding="utf-8") == "my precious parked WIP\n"
    assert rec.code.wipStash not in git(code_wt, "stash", "list", "--format=%H")
    saved_untracked = list(
        (fixture.contract.worktree_group / "scratch").glob(
            "sync-cancel-generation-*/code/untracked/later-owner.txt"
        )
    )
    assert len(saved_untracked) == 1
    assert saved_untracked[0].read_text(encoding="utf-8") == "must survive partial-pin cancel\n"


def test_b4d_partial_pin_cancel_discards_owned_untracked_reapply_after_save_first(
    tmp_path: Path,
) -> None:
    """Partial-pin cancel with parked untracked reapply + later owner untracked restores in one call."""

    fixture = SyncFixture(tmp_path)
    code_wt = fixture.contract.code_worktree
    commit_file(code_wt, "README.md", "leaf conflict\n")
    commit_file(code_wt, "parked.txt", "baseline parked\n")
    pre_code = git(code_wt, "rev-parse", "HEAD")
    (code_wt / "parked.txt").write_text("my precious parked WIP\n", encoding="utf-8")
    (code_wt / "brand-new-untracked.txt").write_text("parked untracked WIP\n", encoding="utf-8")
    commit_file(fixture.code_repo, "README.md", "official conflict\n")
    code_tip = git(fixture.code_repo, "rev-parse", "main")
    fixture.map_official_memory(code_tip)

    stopped = fixture.sync()
    assert stopped.payload["state"] == "sync-resolution-required", stopped.payload
    store = SyncOperationStore(fixture.contract.worktree_group)
    rec = store.read()
    assert isinstance(rec, SyncOperationRecord)
    assert rec.code.wipStash

    # Simulate crash mid-reapply after exact merge commit: resolve & commit the merge, reapply
    # the parked stash (leaving tracked parked.txt + owned untracked brand-new-untracked.txt),
    # add later owner untracked work, then delete journal and drop one memory backup pin.
    (code_wt / "README.md").write_text("resolved merge\n", encoding="utf-8")
    git(code_wt, "add", "README.md")
    git(code_wt, "commit", "--no-verify", "-m", "exact merge head")
    git(code_wt, "stash", "apply", "--index", rec.code.wipStash)
    assert (code_wt / "brand-new-untracked.txt").read_text(encoding="utf-8") == (
        "parked untracked WIP\n"
    )
    (code_wt / "later-owner.txt").write_text("later owner untracked work\n", encoding="utf-8")

    store.path.unlink()
    mem_backup, _mem_source = sync_side_refs(fixture.contract.contract_path, "memory")
    git(fixture.memory_repo, "update-ref", "-d", mem_backup)
    mem_base_ref = sync_side_base_ref(fixture.contract.contract_path, "memory")
    assert git(fixture.memory_repo, "rev-parse", "--verify", mem_base_ref)

    recovered = fixture.sync(resolution_action="cancel")
    assert recovered.returncode == 2
    assert recovered.payload["state"] == "sync-cancel-manual-repair-required", recovered.payload
    summary = str(recovered.payload["summary"])
    assert "restored every complete recoverable side (code)" in summary, summary
    assert "post-sync work remains" not in summary, summary
    assert "later-owner.txt" in summary, summary

    # Single cancel call must restore HEAD, both parked tracked + untracked WIP, drop stash, and save later work.
    assert git(code_wt, "rev-parse", "HEAD") == pre_code
    assert (code_wt / "parked.txt").read_text(encoding="utf-8") == "my precious parked WIP\n"
    assert (code_wt / "brand-new-untracked.txt").read_text(encoding="utf-8") == (
        "parked untracked WIP\n"
    )
    assert not (code_wt / "later-owner.txt").exists()
    assert rec.code.wipStash not in git(code_wt, "stash", "list", "--format=%H")
    saved_untracked = list(
        (fixture.contract.worktree_group / "scratch").glob(
            "sync-cancel-generation-*/code/untracked/later-owner.txt"
        )
    )
    assert len(saved_untracked) == 1
    assert saved_untracked[0].read_text(encoding="utf-8") == "later owner untracked work\n"


# ---- B4e: chmod +x mode-only parked edit survives cancel restore and forward sync ----


def test_b4e_chmod_mode_only_parked_edit_survives_cancel_and_forward_sync(tmp_path: Path) -> None:
    """Mode-only ``chmod +x`` edit is detected by ``cancelled_wip_restored`` and never dropped."""

    # 1. Cancel path: script.sh has ONLY a mode change (100644 -> 100755); README.md conflicts.
    fixture = SyncFixture(tmp_path / "cancel-mode")
    wt = fixture.contract.code_worktree
    commit_file(wt, "script.sh", "#!/bin/sh\necho hi\n")
    commit_file(wt, "README.md", "leaf version\n")
    assert not ((wt / "script.sh").stat().st_mode & stat.S_IXUSR)
    (wt / "script.sh").chmod(0o755)
    assert (wt / "script.sh").stat().st_mode & stat.S_IXUSR

    commit_file(fixture.code_repo, "README.md", "official version\n")
    fixture.map_official_memory(git(fixture.code_repo, "rev-parse", "main"))

    stopped = fixture.sync()
    assert stopped.payload["state"] == "sync-resolution-required", stopped.payload
    store = SyncOperationStore(fixture.contract.worktree_group)
    rec = store.read()
    assert isinstance(rec, SyncOperationRecord)
    assert rec.code.wipStash
    # While script.sh is reset to 100644 on HEAD, cancelled_wip_restored MUST return False!
    assert not ((wt / "script.sh").stat().st_mode & stat.S_IXUSR)
    assert cancelled_wip_restored(rec.code) is False

    cancelled = fixture.sync(resolution_action="cancel")
    assert cancelled.returncode == 0, cancelled.payload
    assert cancelled.payload["state"] == "sync-cancelled", cancelled.payload
    assert (wt / "script.sh").stat().st_mode & stat.S_IXUSR, "chmod +x must survive cancel restore"
    assert cancelled_wip_restored(rec.code) is True or not rec.code.wipStash

    # 2. Forward sync path: ONLY a mode-only edit is dirty on the leaf while official advances cleanly.
    fixture_fwd = SyncFixture(tmp_path / "forward-mode")
    wt_fwd = fixture_fwd.contract.code_worktree
    commit_file(wt_fwd, "script.sh", "#!/bin/sh\necho hi\n")
    (wt_fwd / "script.sh").chmod(0o755)
    commit_file(fixture_fwd.code_repo, "other.txt", "official advance\n")
    fixture_fwd.map_official_memory(git(fixture_fwd.code_repo, "rev-parse", "main"))

    synced = fixture_fwd.sync()
    assert synced.returncode == 0, synced.payload
    assert synced.payload["state"] == "synced", synced.payload
    assert (wt_fwd / "script.sh").stat().st_mode & stat.S_IXUSR, (
        "chmod +x must survive forward sync"
    )
