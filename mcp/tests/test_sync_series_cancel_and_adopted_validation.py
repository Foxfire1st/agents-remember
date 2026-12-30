"""Real-Git regression tests for B1 (lag summary), B2 (series cancel), and B3 (adopted-merge validation)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from agents_remember.application.worktree_services import build_default_worktree_services
from agents_remember.worktrees.activation.atomic_series_activation import (
    activation_path,
    observe_atomic_series,
    publish_atomic_series_selection,
)
from agents_remember.worktrees.activation.atomic_series_activation_transaction import (
    _incomplete_series_result,
    sync_selected_atomic_series_under_authority,
)
from agents_remember.worktrees.modules.args import WorktreeArgs
from agents_remember.worktrees.modules.landing_commit_check import (
    commit_check_hook_id,
    commit_check_trailer,
)
from agents_remember.worktrees.modules.models import WorktreeCommandResult
from agents_remember.worktrees.services import bind_worktree_services, reset_worktree_services
from agents_remember.worktrees.sync_transaction_git import (
    SyncGitProofError,
    create_pinned_ref,
)
from agents_remember.worktrees.sync_transaction_parking import _orphaned_park_stashes
from agents_remember.worktrees.sync_transaction_state import (
    SyncOperationRecord,
    SyncOperationStore,
    SyncSideRecord,
    sync_side_base_ref,
    sync_side_refs,
)
from agents_remember.worktrees.worktree_contract import (
    WorktreeContract,
    load_contract,
    write_contract,
)
from knowledge_conversion_test_support import APP_SIDECAR
from test_closeout_queue import QueueFixture
from test_worktree_sync import SyncFixture, commit_file, git
from test_worktree_sync_knowledge_merge import _converted_lines, _edited, _sidecar


@pytest.fixture(autouse=True)
def _bind_services() -> Iterator[None]:
    bind_worktree_services(build_default_worktree_services())
    try:
        yield
    finally:
        reset_worktree_services()


def _series_contract(tmp_path: Path) -> tuple[QueueFixture, WorktreeContract]:
    fixture = QueueFixture(tmp_path / "world", atomic_b=True, memory_mode="external")
    contract = load_contract(fixture.tasks / "master-b" / "series-contract.md")
    return fixture, contract


def _advance_series_branch(repo: Path, branch: str, name: str, content: str) -> str:
    current = git(repo, "branch", "--show-current")
    if current == branch:
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        git(repo, "add", name)
        git(repo, "commit", "-q", "-m", f"advance {branch} with {name}")
        return git(repo, "rev-parse", "HEAD")
    scratch = repo.parent / f"scratch-{branch.replace('/', '-')}-{name.replace('/', '-')}"
    git(repo, "worktree", "add", "-q", scratch.as_posix(), branch)
    try:
        target = scratch / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        git(scratch, "add", name)
        git(scratch, "commit", "-q", "-m", f"advance {branch} with {name}")
        return git(scratch, "rev-parse", "HEAD")
    finally:
        git(repo, "worktree", "remove", "--force", scratch.as_posix())


def _write_hook(repo: Path, body: str) -> Path:
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(body, encoding="utf-8")
    hook.chmod(0o755)
    return hook


# ---- B1: Incomplete series summary accuracy (preserving INV-STH8F0) ----


def test_b1_incomplete_series_result_names_exact_lagging_legs(tmp_path: Path) -> None:
    """_incomplete_series_result names code-only, memory-only, and both-legs lag accurately."""

    _fixture, contract = _series_contract(tmp_path)
    assert contract.memory_repo_path is not None
    reconciling = publish_atomic_series_selection(contract, "reconciling")
    synced = WorktreeCommandResult(0, {"state": "synced", "summary": "Sync pass completed."})

    # 1. Code-only lag: advance code source branch only.
    _advance_series_branch(
        contract.code_repo_path, contract.code_source_branch, "code_lag.txt", "code lag\n"
    )
    code_only = _incomplete_series_result(synced, reconciling, contract)
    assert code_only is not None
    assert code_only.payload["state"] == "atomic-series-source-pair-incomplete"
    code_summary = str(code_only.payload["summary"])
    assert "code base" in code_summary
    assert "external-memory base" not in code_summary
    code_next = code_only.payload["nextArgs"]
    assert isinstance(code_next, dict)
    assert "sync_source" not in code_next and "memory_sync_choice" not in code_next

    # 2. Both-legs lag (with repository-default provenance).
    _advance_series_branch(
        contract.memory_repo_path, contract.memory_source_branch, "mem_lag.md", "# mem lag\n"
    )
    both = _incomplete_series_result(
        WorktreeCommandResult(
            0,
            {"state": "synced", "syncSource": "repository-default", "summary": "Default pass."},
        ),
        reconciling,
        contract,
        sync_source="repository-default",
    )
    assert both is not None
    both_summary = str(both.payload["summary"])
    assert "code and external-memory bases" in both_summary
    assert "repository-default" in both_summary
    assert "without sync_source" in both_summary
    both_next = both.payload["nextArgs"]
    assert isinstance(both_next, dict)
    assert "sync_source" not in both_next
    assert both_next["memory_sync_choice"] == "merge-memory"

    # 3. Memory-only lag: align code_base_commit while memory lags.
    code_tip = git(contract.code_repo_path, "rev-parse", contract.code_source_branch)
    contract_mem_only = replace(contract, code_base_commit=code_tip)
    write_contract(contract.contract_path, contract_mem_only)
    mem_only = _incomplete_series_result(synced, reconciling, contract_mem_only)
    assert mem_only is not None
    mem_summary = str(mem_only.payload["summary"])
    assert "external-memory base" in mem_summary
    assert "code and external-memory" not in mem_summary
    mem_next = mem_only.payload["nextArgs"]
    assert isinstance(mem_next, dict)
    assert "sync_source" not in mem_next
    assert mem_next["memory_sync_choice"] == "merge-memory"


# ---- B2: Atomic-series cancel without FileNotFoundError & reconciling -> vacant ----


def test_b2_series_cancel_releases_reconciling_after_preflight_refusal_with_absent_sync_dir(
    tmp_path: Path,
) -> None:
    """Cancelling a reconciling series with absent .sync/* after preflight refusal releases cleanly."""

    _fixture, contract = _series_contract(tmp_path)
    assert contract.memory_repo_path is not None
    # Diverge memory so a fresh sync hits memory-sync-choice-required BEFORE creating .sync/*.
    _advance_series_branch(
        contract.memory_repo_path, contract.memory_work_branch, "work_mem.md", "# work\n"
    )
    _advance_series_branch(
        contract.memory_repo_path, contract.memory_source_branch, "src_mem.md", "# src\n"
    )

    stopped = sync_selected_atomic_series_under_authority(
        contract,
        activation_args=WorktreeArgs(contract_path=contract.contract_path, dry_run=False),
        fetch={},
    )
    assert stopped.returncode == 2
    assert stopped.payload["state"] == "memory-sync-choice-required", stopped.payload
    assert observe_atomic_series(contract).state == "reconciling"
    assert not (contract.worktree_group / ".sync").exists()

    cancelled = sync_selected_atomic_series_under_authority(
        contract,
        activation_args=WorktreeArgs(
            contract_path=contract.contract_path,
            resolution_action="cancel",
            dry_run=False,
        ),
        fetch={},
    )
    assert cancelled.returncode == 0, cancelled.payload
    assert cancelled.payload["state"] == "sync-cancelled", cancelled.payload
    assert observe_atomic_series(contract).state == "vacant"
    activation_payload = cancelled.payload["atomicSeriesActivation"]
    assert isinstance(activation_payload, dict)
    assert activation_payload["state"] == "vacant"


def test_b2_series_cancel_releases_reconciling_after_prior_completed_generation(
    tmp_path: Path,
) -> None:
    """Cancelling reconciling after a prior sync-already-completed releases vacant preserving history."""

    _fixture, contract = _series_contract(tmp_path)
    assert contract.memory_repo_path is not None
    # Advance repository-default branches (main) while contract source branch (super) also moves.
    code_main_tip = _advance_series_branch(contract.code_repo_path, "main", "from_main.py", "X=1\n")
    _advance_series_branch(
        contract.code_repo_path, contract.code_source_branch, "from_super.py", "Y=2\n"
    )
    _advance_series_branch(contract.memory_repo_path, "main", "main_note.md", "# main\n")

    # Pass 1: sync_source="repository-default" completes generation 1 (sync-operation.json -> completed)
    # while leaving activation reconciling because contract bases still lag super (INV-STH8F0).
    pass1 = sync_selected_atomic_series_under_authority(
        contract,
        activation_args=WorktreeArgs(
            contract_path=contract.contract_path,
            sync_source="repository-default",
            memory_sync_choice="merge-memory",
            dry_run=False,
        ),
        fetch={},
    )
    assert pass1.returncode == 2
    assert pass1.payload["state"] == "atomic-series-source-pair-incomplete", pass1.payload
    assert observe_atomic_series(contract).state == "reconciling"
    completed_before = SyncOperationStore(contract.worktree_group).read()
    assert isinstance(completed_before, SyncOperationRecord)
    assert completed_before.phase == "completed"
    code_head_before = git(contract.code_repo_path, "rev-parse", contract.code_work_branch)
    git(contract.code_repo_path, "merge-base", "--is-ancestor", code_main_tip, code_head_before)
    sync_log_before = load_contract(contract.contract_path).sync_log

    # Cancel releases reconciling -> vacant without rolling back the completed generation.
    cancelled = sync_selected_atomic_series_under_authority(
        contract,
        activation_args=WorktreeArgs(
            contract_path=contract.contract_path,
            resolution_action="cancel",
            dry_run=False,
        ),
        fetch={},
    )
    assert cancelled.returncode == 0, cancelled.payload
    assert cancelled.payload["state"] == "sync-cancelled", cancelled.payload
    assert (
        "no active sync transaction remained to roll back"
        in str(cancelled.payload["summary"]).lower()
    )
    assert observe_atomic_series(contract).state == "vacant"
    assert git(contract.code_repo_path, "rev-parse", contract.code_work_branch) == code_head_before
    assert load_contract(contract.contract_path).sync_log == sync_log_before
    completed_after = SyncOperationStore(contract.worktree_group).read()
    assert isinstance(completed_after, SyncOperationRecord)
    assert completed_after.phase == "completed"


def test_b2_series_cancel_refuses_release_on_active_pins_or_wrong_owner(tmp_path: Path) -> None:
    """Cancel never releases reconciling when active authority pins remain or another owner calls."""

    _fixture, contract = _series_contract(tmp_path)
    publish_atomic_series_selection(contract, "reconciling")

    # Active stray pin -> cancel refuses release (keeps reconciling).
    backup_ref, _source_ref = sync_side_refs(contract.contract_path, "code")
    head_oid = git(contract.code_repo_path, "rev-parse", contract.code_work_branch)
    create_pinned_ref(contract.code_repo_path, backup_ref, head_oid)

    refused_pins = sync_selected_atomic_series_under_authority(
        contract,
        activation_args=WorktreeArgs(
            contract_path=contract.contract_path,
            resolution_action="cancel",
            dry_run=False,
        ),
        fetch={},
    )
    assert refused_pins.returncode == 2
    assert observe_atomic_series(contract).state == "reconciling"
    git(contract.code_repo_path, "update-ref", "-d", backup_ref)

    # Active leftover .sync/code worktree with conflict -> cancel refuses release.
    leftover = contract.worktree_group / ".sync" / "code"
    leftover.mkdir(parents=True, exist_ok=True)
    refused_orphan = sync_selected_atomic_series_under_authority(
        contract,
        activation_args=WorktreeArgs(
            contract_path=contract.contract_path,
            resolution_action="cancel",
            dry_run=False,
        ),
        fetch={},
    )
    assert refused_orphan.returncode == 2
    assert observe_atomic_series(contract).state == "reconciling"
    leftover.rmdir()

    # Wrong owner (activation snapshot corrupted/mismatched) -> refuses without releasing.
    act_path = activation_path(contract.coordination_root, contract)
    data = json.loads(act_path.read_text(encoding="utf-8"))
    data["selectedMaster"] = {"repository": contract.repo_name, "path": "other-master/task.json"}
    act_path.write_text(json.dumps(data), encoding="utf-8")
    wrong_owner = sync_selected_atomic_series_under_authority(
        contract,
        activation_args=WorktreeArgs(
            contract_path=contract.contract_path,
            resolution_action="cancel",
            dry_run=False,
        ),
        fetch={},
    )
    assert wrong_owner.returncode == 2
    assert wrong_owner.payload["state"] == "atomic-series-activation-selected-contract-mismatch"


def test_b2_permanent_leaf_missing_checkout_or_unreadable_stash_fails_closed(
    tmp_path: Path,
) -> None:
    """Permanent leaf checkouts never swallow missing directory or unreadable stash stack."""

    fixture = SyncFixture(tmp_path)
    contract = fixture.contract
    head = git(contract.code_worktree, "rev-parse", "HEAD")
    backup, source = sync_side_refs(contract.contract_path, "code")
    base_ref = sync_side_base_ref(contract.contract_path, "code")

    missing_side = SyncSideRecord(
        side="code",
        repository=contract.code_repo_path.as_posix(),
        worktree=(tmp_path / "does-not-exist").as_posix(),
        sourceBranch=contract.code_source_branch,
        workBranch=contract.code_work_branch,
        sourceCommit=head,
        preSyncHead=head,
        baseCommit=contract.code_base_commit,
        backupRef=backup,
        sourceBackupRef=source,
        baseBackupRef=base_ref,
        plan="merge",
        temporary=False,
    )
    with pytest.raises(SyncGitProofError, match="missing"):
        _orphaned_park_stashes(contract, missing_side, set())

    non_git_dir = tmp_path / "not-a-git-worktree"
    non_git_dir.mkdir()
    unreadable_side = missing_side.model_copy(update={"worktree": non_git_dir.as_posix()})
    with pytest.raises(SyncGitProofError, match=r"stash|not a git repository|inspect"):
        _orphaned_park_stashes(contract, unreadable_side, set())

    # Contrast: temporary series side safely returns [] when its .sync/* directory is absent.
    temp_side = missing_side.model_copy(update={"temporary": True})
    assert _orphaned_park_stashes(contract, temp_side, set()) == []


# ---- B3 [P0]: Adopted manual-merge validation bypass prevention ----


def test_b3_manual_commit_with_crossing_conflict_marker_is_refused_and_preserves_refusal(
    tmp_path: Path,
) -> None:
    """Manual ``git commit --no-verify`` over a crossing-conflict stop is refused on continue and resume."""

    lines = _converted_lines(tmp_path)
    base = _sidecar(lines.leaf)
    lines.on_leaf({APP_SIDECAR: _edited(base, "1", note="leaf authored note")})
    lines.on_line({APP_SIDECAR: _edited(base, "1", note="line authored note")})

    stopped = lines.merge()
    assert stopped["state"] == "sync-resolution-required", stopped
    assert "crossing-conflict" in (lines.leaf / APP_SIDECAR).read_text(encoding="utf-8")

    # Bypass via manual git add + git commit --no-verify leaving crossing-conflict marker in tree.
    git(lines.leaf, "add", APP_SIDECAR)
    git(lines.leaf, "commit", "--no-verify", "--no-edit")

    # 1. Continue MUST refuse and journal validationRefusal (never adopt).
    continued = lines.sync(resolution_action="continue")
    assert continued["state"] == "sync-knowledge-validation-refused", continued
    assert "validationRefusal" in continued
    store = SyncOperationStore(lines.fixture.contract.worktree_group)
    rec = store.read()
    assert isinstance(rec, SyncOperationRecord)
    assert rec.phase == "memory-resolution-required"
    assert rec.validationRefusal is not None

    # 2. Even if phase were running-memory, plain resume (_reconcile_completed_sides) MUST also refuse
    # and preserve validationRefusal!
    store.write(rec.model_copy(update={"phase": "running-memory"}))
    resumed = lines.sync()
    assert resumed["state"] == "sync-knowledge-validation-refused", resumed
    rec_after = store.read()
    assert isinstance(rec_after, SyncOperationRecord)
    assert rec_after.phase == "running-memory"
    assert rec_after.validationRefusal is not None


def test_b3_manual_commit_tracking_memory_md_is_refused_preserving_validation_refusal(
    tmp_path: Path,
) -> None:
    """Manual commit that tracks memory.md is refused on continue/resume; index cleanup cannot fix it."""

    lines = _converted_lines(tmp_path)
    base = _sidecar(lines.leaf)
    lines.on_leaf({APP_SIDECAR: _edited(base, "1", note="leaf authored note")})
    lines.on_line({APP_SIDECAR: _edited(base, "1", note="line authored note")})

    stopped = lines.merge()
    assert stopped["state"] == "sync-resolution-required", stopped

    # First trigger a genuine validator refusal so record.validationRefusal is populated.
    git(lines.leaf, "add", APP_SIDECAR)
    first_refused = lines.sync(resolution_action="continue")
    assert first_refused["state"] == "sync-knowledge-validation-refused", first_refused

    # Now fix the sidecar JSON cleanly, BUT stage and commit memory.md manually.
    resolved = _edited(base, "1", note="cleanly resolved note")
    (lines.leaf / APP_SIDECAR).write_bytes(resolved)
    (lines.leaf / "memory.md").write_text(
        "# derived ledger committed by mistake\n", encoding="utf-8"
    )
    git(lines.leaf, "add", APP_SIDECAR)
    git(lines.leaf, "add", "-f", "memory.md")
    git(lines.leaf, "commit", "--no-verify", "--no-edit")

    # Continue refuses tracked memory.md AND preserves the prior validationRefusal!
    refused = lines.sync(resolution_action="continue")
    assert refused["state"] == "sync-resolution-incomplete", refused
    assert "memory.md" in str(refused["summary"])
    assert "validationRefusal" in refused
    store = SyncOperationStore(lines.fixture.contract.worktree_group)
    rec = store.read()
    assert isinstance(rec, SyncOperationRecord)
    assert rec.phase == "memory-resolution-required"
    assert rec.validationRefusal is not None


def test_b3_genuine_crash_after_valid_memory_commit_still_adopts_cleanly(tmp_path: Path) -> None:
    """A valid committed memory merge (no tracked memory.md, valid MIK-R22) adopts cleanly on crash resume."""

    lines = _converted_lines(tmp_path)
    base = _sidecar(lines.leaf)
    lines.on_leaf({APP_SIDECAR: _edited(base, "1", note="leaf authored note")})
    lines.on_line({APP_SIDECAR: _edited(base, "1", note="line authored note")})

    stopped = lines.merge()
    assert stopped["state"] == "sync-resolution-required", stopped

    # Produce a genuinely valid merge commit (clean sidecar, no tracked memory.md), simulating crash
    # right after commit before journal updated.
    resolved = _edited(base, "1", note="cleanly resolved note")
    (lines.leaf / APP_SIDECAR).write_bytes(resolved)
    git(lines.leaf, "add", APP_SIDECAR)
    git(lines.leaf, "rm", "--cached", "--force", "--ignore-unmatch", "memory.md")
    git(lines.leaf, "commit", "--no-edit")

    store = SyncOperationStore(lines.fixture.contract.worktree_group)
    rec = store.read()
    assert isinstance(rec, SyncOperationRecord)
    store.write(rec.model_copy(update={"phase": "running-memory"}))

    adopted = lines.sync()
    assert adopted["state"] == "synced", adopted
    final = store.read()
    assert isinstance(final, SyncOperationRecord)
    assert final.phase == "completed"
    assert final.validationRefusal is None


def test_b3_unverified_manual_code_commit_with_runnable_hook_is_refused(
    tmp_path: Path,
) -> None:
    """Manual code ``git commit --no-verify`` bypassing a failing runnable hook is refused."""

    fixture = SyncFixture(tmp_path)
    worktree = fixture.contract.code_worktree
    commit_file(worktree, "README.md", "leaf version")
    commit_file(fixture.code_repo, "README.md", "official version")
    code_tip = git(fixture.code_repo, "rev-parse", "main")
    fixture.map_official_memory(code_tip)

    stopped = fixture.sync()
    assert stopped.payload["state"] == "sync-resolution-required", stopped.payload
    _write_hook(fixture.code_repo, "#!/bin/sh\necho 'lint failed' >&2\nexit 1\n")

    # Bypass hook with manual git commit --no-verify.
    (worktree / "README.md").write_text("bad resolved code\n", encoding="utf-8")
    git(worktree, "add", "README.md")
    git(worktree, "commit", "--no-verify", "--no-edit")

    # 1. Continue MUST refuse.
    refused_continue = fixture.sync(resolution_action="continue")
    assert refused_continue.returncode == 2
    assert refused_continue.payload["state"] == "sync-resolution-incomplete", (
        refused_continue.payload
    )
    assert "Commit-Check-Pass" in str(refused_continue.payload["summary"])

    # 2. Resume in running-code MUST also refuse.
    store = SyncOperationStore(fixture.contract.worktree_group)
    rec = store.read()
    assert isinstance(rec, SyncOperationRecord)
    store.write(rec.model_copy(update={"phase": "running-code"}))
    refused_resume = fixture.sync()
    assert refused_resume.returncode == 2
    assert refused_resume.payload["state"] == "sync-git-proof-failed", refused_resume.payload
    assert "Commit-Check-Pass" in str(refused_resume.payload["summary"])


def test_b3_valid_stamped_and_hookless_code_commits_adopt_cleanly(tmp_path: Path) -> None:
    """Genuine crash adoption succeeds for stamped hooked commits (no rerun) and hookless repos."""

    # 1. Genuine crash after stamped Commit-Check-Pass commit adopts WITHOUT rerunning hook.
    fixture_ok = SyncFixture(tmp_path / "ok-case")
    wt_ok = fixture_ok.contract.code_worktree
    commit_file(wt_ok, "README.md", "leaf version")
    commit_file(fixture_ok.code_repo, "README.md", "official version")
    code_tip_ok = git(fixture_ok.code_repo, "rev-parse", "main")
    fixture_ok.map_official_memory(code_tip_ok)
    stopped_ok = fixture_ok.sync()
    assert stopped_ok.payload["state"] == "sync-resolution-required", stopped_ok.payload

    hook_runs = tmp_path / "stamped-hook-runs.log"
    _write_hook(
        fixture_ok.code_repo,
        f"#!/bin/sh\necho ran >> {hook_runs.as_posix()}\nexit 0\n",
    )
    (wt_ok / "README.md").write_text("verified resolved code\n", encoding="utf-8")
    git(wt_ok, "add", "README.md")
    tree_oid = git(wt_ok, "write-tree")
    hook_id = commit_check_hook_id(wt_ok)
    git(
        wt_ok,
        "commit",
        "--no-verify",
        "-m",
        f"Merge commit\n\n{commit_check_trailer(tree_oid, hook_id)}",
    )
    store_ok = SyncOperationStore(fixture_ok.contract.worktree_group)
    rec_ok = store_ok.read()
    assert isinstance(rec_ok, SyncOperationRecord)
    store_ok.write(rec_ok.model_copy(update={"phase": "running-code"}))

    adopted = fixture_ok.sync()
    assert adopted.returncode == 0, adopted.payload
    assert adopted.payload["state"] == "synced", adopted.payload
    assert not hook_runs.exists(), "stamped commit with matching tree/hook should not rerun hook"

    # 2. Hookless repo genuine crash adoption still succeeds cleanly.
    fixture_hl = SyncFixture(tmp_path / "hookless-case")
    wt_hl = fixture_hl.contract.code_worktree
    commit_file(wt_hl, "README.md", "leaf version")
    commit_file(fixture_hl.code_repo, "README.md", "official version")
    code_tip_hl = git(fixture_hl.code_repo, "rev-parse", "main")
    fixture_hl.map_official_memory(code_tip_hl)
    assert fixture_hl.sync().payload["state"] == "sync-resolution-required"
    (wt_hl / "README.md").write_text("hookless resolved\n", encoding="utf-8")
    git(wt_hl, "add", "README.md")
    git(wt_hl, "commit", "--no-edit")
    adopted_hl = fixture_hl.sync(resolution_action="continue")
    assert adopted_hl.returncode == 0, adopted_hl.payload
    assert adopted_hl.payload["state"] == "synced", adopted_hl.payload
