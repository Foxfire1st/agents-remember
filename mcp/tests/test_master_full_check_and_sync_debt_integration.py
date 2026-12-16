"""End-to-end integration tests for pre-PR master gate, hooks, sync stale debt, and unpushed default guard (L92-R2..L92-R5)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from agents_remember.application.knowledge_worklist.leaf import leaf_worklist
from agents_remember.application.landing_answer_shapes import project_landing_answer
from agents_remember.application.tool_response import complete_tool_response
from agents_remember.application.worktree_services import build_default_worktree_services
from agents_remember.application.worktree_tools import (
    worktree_integrate_tool,
    worktree_sync_tool,
)
from agents_remember.certification.repository_profiles import (
    load_repository_profile,
    resolve_repository_profile_selection,
)
from agents_remember.certification.repository_profiles.models import (
    RepositoryCertificationProfile,
    repository_profile_digest,
)
from agents_remember.cli import master_full_check as cli_master_full_check
from agents_remember.cli import verify_master_push as cli_verify_master_push
from agents_remember.install.runtime import RuntimeInstallRequest, install_runtime_from_config
from agents_remember.kernel.memory_init import (
    LAYOUT_MARKER_TEXT,
    MEMORY_PRE_PUSH_HOOK_MARKER,
    provision_memory_pre_push_hook,
)
from agents_remember.kernel.primitives.runtime_config import load_config
from agents_remember.mcp.tools.enclosure_adoption import (
    EnclosureAdoptionRequest,
    worktree_enclosure_adopt_payload,
)
from agents_remember.models.knowledge_files.canonical import canonical_text
from agents_remember.models.knowledge_files.documents import (
    LAYOUT_MARKER_PATH,
    file_sidecar_path,
)
from agents_remember.models.worktree import SyncResolutionInput
from agents_remember.tasks import SubTaskRef, write_task_doc
from agents_remember.worktrees import services as wt_services
from agents_remember.worktrees.activation.atomic_series_activation import observe_atomic_series
from agents_remember.worktrees.integration.integration_branch_authority import (
    IntegrationBranchAuthorityError,
)
from agents_remember.worktrees.integration.landing_debt.sidecar import verify_pre_pr_attestation
from agents_remember.worktrees.integration.sync_debt.stale_entries import (
    SYNC_STALE_ENTRIES_FILENAME,
    read_sync_stale_entries,
    sync_stale_entries_path,
)
from agents_remember.worktrees.modules.quality.gate import (
    REPORT_DIRECTORY_NAME,
    TEST_RESULTS_REPORT_NAME,
    QualityGatePlan,
    QualityGateTarget,
)
from agents_remember.worktrees.modules.quality.master_full_check import (
    MASTER_FULL_CHECK_NOT_ATTESTED_CODE,
    MASTER_FULL_CHECK_UNCONFIGURED_CODE,
)
from agents_remember.worktrees.modules.quality.published_manifest import REPORT_SET_MANIFEST
from agents_remember.worktrees.outside_scratch import record_for
from agents_remember.worktrees.worktree_contract import (
    ContractTask,
    RepoBranchPlan,
    WorktreeContract,
    default_series_contract,
    leaf_enclosure_path,
    load_contract,
    write_contract,
)
from test_closeout_queue import QueueFixture
from test_knowledge_closeout_gate import anchor_at, commit, invariant
from test_task_execution_topology import REPOSITORY, _master
from test_worktree_support import init_repo
from test_worktree_sync import SyncFixture

pytestmark = pytest.mark.integration

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CODE_PRE_PUSH_HOOK = _REPO_ROOT / ".githooks" / "pre-push"


@pytest.fixture(autouse=True)
def _bind_services() -> Iterator[None]:
    wt_services.bind_worktree_services(build_default_worktree_services())
    yield
    wt_services.reset_worktree_services()


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    merged_env = {**os.environ, **(env or {})}
    return subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=T", *args],
        cwd=repo,
        env=merged_env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _run_push(repo: Path, branch: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "push", "origin", branch],
        cwd=repo,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def _snapshot_tree_mtimes(roots: list[Path]) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    for root in roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            try:
                st = path.lstat()
            except OSError:
                continue
            snap[path.as_posix()] = (st.st_mtime_ns, st.st_size)
    return snap


def _write_user_settings(
    xdg_root: Path, *, master_full_check: bool, memory_cap: int | None = None
) -> Path:
    cfg = xdg_root / "agents-remember" / "settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    qg: dict[str, Any] = {"masterFullCheck": master_full_check}
    if memory_cap is not None:
        qg["memoryCapBytes"] = memory_cap
    cfg.write_text(json.dumps({"orchestration": {"qualityGate": qg}}), encoding="utf-8")
    return cfg


def _write_admitted_profile(repo_root: Path, *, repo_id: str, rel_path: str) -> tuple[str, str]:
    raw_profile = json.loads(
        (_REPO_ROOT / "mcp" / "certification-profile-v1.json").read_text(encoding="utf-8")
    )
    raw_profile["repositoryId"] = repo_id
    parsed = RepositoryCertificationProfile.model_validate(raw_profile)
    raw_profile["profileDigest"] = repository_profile_digest(parsed)
    profile_path = repo_root / rel_path
    profile_path.parent.mkdir(parents=True, exist_ok=True)
    profile_path.write_text(json.dumps(raw_profile, indent=2) + "\n", encoding="utf-8")
    admitted = load_repository_profile(repo_id, repo_root, Path(rel_path))
    selection = resolve_repository_profile_selection(
        admitted.canonical, purpose="closeout", mode="full"
    )
    return admitted.canonical.profileDigest, selection.selectionId


def _write_pr_settings_and_adopt(
    tmp_path: Path,
    contract: WorktreeContract,
    *,
    coord: Path,
    workspace: Path,
    with_profile: bool,
) -> tuple[WorktreeContract, Path]:
    profile_rel: str | None = None
    if with_profile:
        profile_rel = "ci/certification-profile.json"
        _write_admitted_profile(contract.code_repo_path, repo_id=REPOSITORY, rel_path=profile_rel)
    cfg_path = tmp_path / "mcp-settings.json"
    repo_entry: dict[str, object] = {}
    if profile_rel is not None:
        repo_entry["certificationProfile"] = profile_rel
    cfg_path.write_text(
        json.dumps(
            {
                "coordinationRoot": coord.as_posix(),
                "workspaceRoot": workspace.as_posix(),
                "repositories": {REPOSITORY: repo_entry},
            }
        ),
        encoding="utf-8",
    )
    adopt_cfg = load_config(cfg_path)
    adopt_preview = worktree_enclosure_adopt_payload(
        adopt_cfg,
        EnclosureAdoptionRequest(
            contract_path=contract.contract_path.as_posix(),
            expected_worktree_group=contract.worktree_group.as_posix(),
            rationale="test fixture adoption",
            dry_run=True,
            approved=False,
        ),
    )
    assert adopt_preview["ok"] is True, adopt_preview
    adopted = worktree_enclosure_adopt_payload(
        adopt_cfg,
        EnclosureAdoptionRequest(
            contract_path=contract.contract_path.as_posix(),
            expected_worktree_group=contract.worktree_group.as_posix(),
            rationale="test fixture adoption",
            dry_run=False,
            approved=True,
            expected_publication_request_id=str(adopt_preview["publicationRequestId"]),
        ),
    )
    assert adopted["ok"] is True, adopted
    return load_contract(contract.contract_path), cfg_path


def _write_pr_task_docs_and_contracts(
    contract: WorktreeContract,
    *,
    name: str,
    code_wt: Path,
    mem_wt: Path,
    mem_base: str,
) -> WorktreeContract:
    code_head = _git(code_wt, "rev-parse", "HEAD")
    mem_head = _git(mem_wt, "rev-parse", "HEAD")
    contract.task_root.mkdir(parents=True, exist_ok=True)
    leaf_slug = "01_done"
    master_doc = _master(identity=name, execution_nature="atomic").model_copy(
        update={
            "status": "Completed",
            "subTasks": [
                SubTaskRef(
                    number="01",
                    name="Completed leaf",
                    file=f"{leaf_slug}.json",
                    status="Completed",
                )
            ],
        }
    )
    write_task_doc(contract.task_root, master_doc)
    write_task_doc(
        contract.task_root,
        master_doc.model_copy(
            update={
                "kind": "subTask",
                "id": "01",
                "slug": leaf_slug,
                "master": master_doc.id,
                "status": "Completed",
                "subTasks": [],
                "executionNature": None,
                "executionGraph": None,
            }
        ),
    )
    scratch_rec = record_for(contract)
    write_contract(
        contract.contract_path,
        replace(
            contract,
            code_worktree=code_wt,
            memory_worktree=mem_wt,
            memory_base_commit=mem_base,
            code_commit=code_head,
            memory_content_commit=mem_head,
            cleanup="pending",
            closeout_status="not-started",
            integration_status="not-started",
            integrated_code_commit="",
            integrated_memory_content_commit="",
            outside_scratch_root=scratch_rec.root.as_posix(),
            outside_scratch_generation=scratch_rec.generation,
            outside_scratch_marker_sha256=scratch_rec.marker_sha256,
        ),
    )
    loaded = load_contract(contract.contract_path)
    done_leaf_path = leaf_enclosure_path(loaded.task_root, "01")
    done_leaf_path.parent.mkdir(parents=True, exist_ok=True)
    write_contract(
        done_leaf_path,
        replace(
            loaded,
            contract_path=done_leaf_path,
            parent_contract_path=loaded.contract_path,
            kind="leaf",
            leaf_id="01",
            code_source_branch=loaded.code_work_branch,
            memory_source_branch=loaded.memory_work_branch,
            code_work_branch=f"ar/{name}-01",
            memory_work_branch=f"ar/{name}-01",
            closeout_status="completed",
            integration_status="completed",
            cleanup="completed",
            code_commit=code_head,
            memory_content_commit=mem_head,
            integrated_code_commit=code_head,
            integrated_memory_content_commit=mem_head,
        ),
    )
    return loaded


def _configure_pr_series(
    tmp_path: Path,
    *,
    name: str = "r92_pr_master",
    with_profile: bool = False,
) -> tuple[WorktreeContract, Path]:
    coord = tmp_path / "coord"
    workspace = tmp_path / "ws"
    code_repo = workspace / REPOSITORY
    memory_repo = coord / "memory-repos" / f"ar-{REPOSITORY}"
    code_repo.mkdir(parents=True, exist_ok=True)
    memory_repo.mkdir(parents=True, exist_ok=True)
    code_base = init_repo(code_repo)
    _git(code_repo, "config", "agents-remember.defaultBranch", "main")

    init_repo(memory_repo)
    _git(memory_repo, "config", "agents-remember.defaultBranch", "main")

    settings_file = memory_repo / "system" / "settings.json"
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text(
        json.dumps({"version": 2, "landing": {"workflow": "pull-request"}}), encoding="utf-8"
    )
    layout_file = memory_repo / LAYOUT_MARKER_PATH
    layout_file.parent.mkdir(parents=True, exist_ok=True)
    layout_file.write_text(LAYOUT_MARKER_TEXT, encoding="utf-8")
    _git(memory_repo, "add", "system/settings.json", LAYOUT_MARKER_PATH)
    _git(memory_repo, "commit", "-m", "enable pull-request landing workflow and v2 layout")
    mem_base = _git(memory_repo, "rev-parse", "HEAD")

    _git(code_repo, "branch", f"ar/{name}", code_base)
    _git(memory_repo, "branch", f"ar/{name}", mem_base)

    contract = default_series_contract(
        ContractTask(
            name=name,
            repo_name=REPOSITORY,
            coordination_root=coord,
            workflow_kind="light-task",
            memory_mode="external",
        ),
        code=RepoBranchPlan(
            repo_path=code_repo,
            source_branch="main",
            work_branch=f"ar/{name}",
            base_commit=code_base,
        ),
        memory=RepoBranchPlan(
            repo_path=memory_repo,
            source_branch="main",
            work_branch=f"ar/{name}",
            base_commit=mem_base,
        ),
    )
    code_wt = contract.worktree_group / name
    mem_wt = contract.worktree_group / f"memory-{name}"
    contract.worktree_group.mkdir(parents=True, exist_ok=True)
    _git(code_repo, "worktree", "add", code_wt.as_posix(), contract.code_work_branch)
    _git(memory_repo, "worktree", "add", mem_wt.as_posix(), contract.memory_work_branch)

    (code_wt / "src_change.py").write_text("VALUE = 42\n", encoding="utf-8")
    _git(code_wt, "add", "src_change.py")
    _git(code_wt, "commit", "-m", "series code change")
    loaded = _write_pr_task_docs_and_contracts(
        contract,
        name=name,
        code_wt=code_wt,
        mem_wt=mem_wt,
        mem_base=mem_base,
    )
    return _write_pr_settings_and_adopt(
        tmp_path, loaded, coord=coord, workspace=workspace, with_profile=with_profile
    )


def test_r2_pre_pr_master_preview_pure_read_only_toggle_off_and_on(tmp_path: Path) -> None:
    contract, cfg_path = _configure_pr_series(tmp_path, with_profile=False)
    config = load_config(cfg_path)
    xdg = tmp_path / "xdg"
    _write_user_settings(xdg, master_full_check=False)

    watch_roots = [contract.contract_path.parent, contract.worktree_group]
    before_snap = _snapshot_tree_mtimes(watch_roots)

    with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}):
        res_off = worktree_integrate_tool(
            config, contract_path=contract.contract_path.as_posix(), dry_run=True
        )
    after_snap = _snapshot_tree_mtimes(watch_roots)

    assert res_off["ok"] is True, res_off
    assert res_off["state"] == "would-integrate"
    assert res_off["prePrPreview"] is True
    assert res_off["releaseIntent"] == "final"
    assert res_off["masterFullCheck"] == {"enabled": False, "state": "disabled"}
    assert res_off["knowledgeGate"] == {"state": "pass"}
    assert before_snap == after_snap, "pure read-only preview must not mutate files or mtimes"

    # Toggle OFF still enforces MIK-R09: dirty worktree refuses cleanly.
    dirty_file = contract.code_worktree / "uncommitted.txt"
    dirty_file.write_text("dirty\n", encoding="utf-8")
    with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}):
        res_dirty = worktree_integrate_tool(
            config, contract_path=contract.contract_path.as_posix(), dry_run=True
        )
    dirty_file.unlink()
    assert res_dirty["ok"] is False
    assert res_dirty["code"] == "series-worktree-dirty"

    # Toggle ON without certificationProfile refuses unconfigured (zero host fallback).
    _write_user_settings(xdg, master_full_check=True)
    with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}):
        res_unconf = worktree_integrate_tool(
            config, contract_path=contract.contract_path.as_posix(), dry_run=True
        )
    assert res_unconf["ok"] is False
    assert res_unconf["code"] == MASTER_FULL_CHECK_UNCONFIGURED_CODE

    # Configure certificationProfile -> now refuses not-attested naming 5-tuple + producer command.
    profile_rel = "ci/certification-profile.json"
    raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    raw_cfg["repositories"][REPOSITORY]["certificationProfile"] = profile_rel
    cfg_path.write_text(json.dumps(raw_cfg), encoding="utf-8")
    config_with_profile = load_config(cfg_path)

    with (
        patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}),
        patch(
            "agents_remember.worktrees.modules.quality.master_full_check._profile_expectation",
            return_value=("a" * 64, "closeout-full"),
        ),
    ):
        before_on = _snapshot_tree_mtimes(watch_roots)
        res_unatt = worktree_integrate_tool(
            config_with_profile, contract_path=contract.contract_path.as_posix(), dry_run=True
        )
        after_on = _snapshot_tree_mtimes(watch_roots)

    assert res_unatt["ok"] is False
    assert res_unatt["code"] == MASTER_FULL_CHECK_NOT_ATTESTED_CODE
    assert "agents_remember.cli.master_full_check" in str(res_unatt.get("detail", ""))
    assert before_on == after_on, "refused pre-PR preview must also remain pure read-only"

    # dry_run=False on PR series still refuses (does not enter preview).
    with (
        patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}),
        pytest.raises(IntegrationBranchAuthorityError, match="PR landing plane"),
    ):
        worktree_integrate_tool(
            config_with_profile, contract_path=contract.contract_path.as_posix(), dry_run=False
        )

    _assert_active_leaf_refuses(contract, config_with_profile, xdg)


def _assert_active_leaf_refuses(
    contract: WorktreeContract, config_with_profile: Any, xdg: Path
) -> None:
    leaf_path = leaf_enclosure_path(contract.task_root, "leaf-01")
    leaf_path.parent.mkdir(parents=True, exist_ok=True)
    leaf_contract = replace(
        contract,
        contract_path=leaf_path,
        kind="leaf",
        leaf_id="leaf-01",
        integration_status="not-started",
    )
    write_contract(leaf_contract.contract_path, leaf_contract)
    with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}):
        res_leaf = worktree_integrate_tool(
            config_with_profile, contract_path=contract.contract_path.as_posix(), dry_run=True
        )
    assert res_leaf["ok"] is False
    assert res_leaf["code"] == "active-unintegrated-leaves"
    shutil.rmtree(leaf_path.parent)


def _setup_push_remotes_and_hooks(
    tmp_path: Path, contract: WorktreeContract, memory_repo: Path, config: Any
) -> None:
    code_bare = tmp_path / "code-origin.git"
    mem_bare = tmp_path / "mem-origin.git"
    _git(tmp_path, "init", "--bare", code_bare.as_posix())
    _git(tmp_path, "init", "--bare", mem_bare.as_posix())
    _git(contract.code_repo_path, "remote", "add", "origin", code_bare.as_posix())
    _git(memory_repo, "remote", "add", "origin", mem_bare.as_posix())
    _git(contract.code_repo_path, "push", "origin", contract.code_source_branch)
    _git(memory_repo, "push", "origin", contract.memory_source_branch)

    code_hooks = tmp_path / "code-hooks"
    code_hooks.mkdir()
    shutil.copy2(_CODE_PRE_PUSH_HOOK, code_hooks / "pre-push")
    os.chmod(code_hooks / "pre-push", 0o755)
    stub_gate = code_hooks / "_gate.sh"
    stub_gate.write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
    os.chmod(stub_gate, 0o755)
    _git(contract.code_repo_path, "config", "core.hooksPath", code_hooks.as_posix())

    hook_status = provision_memory_pre_push_hook(memory_repo, python_executable=sys.executable)
    assert hook_status["state"] == "installed"
    mem_hook_path = Path(hook_status["path"])
    assert MEMORY_PRE_PUSH_HOOK_MARKER in mem_hook_path.read_text(encoding="utf-8")

    install_res = install_runtime_from_config(config, RuntimeInstallRequest(dry_run=True))
    assert install_res["ok"] is True
    assert REPOSITORY in install_res.get("memoryPrePushHooks", {})


def _assert_unattested_and_fail_closed_pushes(
    tmp_path: Path, contract: WorktreeContract, memory_repo: Path, hook_env: dict[str, str]
) -> None:
    _git(contract.code_repo_path, "branch", "ar/leaf-ordinary", contract.code_work_branch)
    _git(contract.code_repo_path, "push", "origin", "ar/leaf-ordinary", env=hook_env)

    code_push_unatt = _run_push(contract.code_repo_path, contract.code_work_branch, hook_env)
    assert code_push_unatt.returncode != 0
    assert "master_full_check" in code_push_unatt.stderr

    mem_push_unatt = _run_push(memory_repo, contract.memory_work_branch, hook_env)
    assert mem_push_unatt.returncode != 0
    assert "master_full_check" in mem_push_unatt.stderr

    bad_py = tmp_path / "no-ar-python"
    bad_py.write_text("#!/usr/bin/env sh\nexit 1\n", encoding="utf-8")
    os.chmod(bad_py, 0o755)
    fail_closed = _run_push(
        contract.code_repo_path,
        contract.code_work_branch,
        {**hook_env, "AR_VERIFY_PYTHON": bad_py.as_posix()},
    )
    assert fail_closed.returncode != 0
    assert "runtime_install" in fail_closed.stderr


def _assert_produced_attestation_and_cli_verifier(
    contract: WorktreeContract,
    config: Any,
    cfg_path: Path,
    expected_manifest_sha: str,
) -> None:
    preview_ok = worktree_integrate_tool(
        config, contract_path=contract.contract_path.as_posix(), dry_run=True
    )
    assert preview_ok["ok"] is True, preview_ok
    assert preview_ok["masterFullCheck"]["state"] == "passed"
    att_file = Path(preview_ok["masterFullCheck"]["attestationPath"])
    att_data = json.loads(att_file.read_text(encoding="utf-8"))
    assert att_data["retainedManifestSha256"] == expected_manifest_sha
    assert Path(att_data["retainedManifestPath"]).is_file()
    assert Path(att_data["retainedReportPath"]).is_file()
    assert (
        verify_pre_pr_attestation(
            contract,
            code_commit=att_data["codeCommit"],
            memory_commit=att_data["memoryContentCommit"],
        )
        == "passed"
    )
    verify_rc = cli_verify_master_push.main(
        [
            "--repo",
            contract.code_repo_path.as_posix(),
            "--branch",
            contract.code_work_branch,
            "--commit",
            att_data["codeCommit"],
            "--config",
            cfg_path.as_posix(),
            "--json",
        ]
    )
    assert verify_rc == 0
    bad_refspec_rc = cli_verify_master_push.main(
        [
            "--repo",
            contract.code_repo_path.as_posix(),
            "--branch",
            contract.code_work_branch,
            "--commit",
            contract.code_base_commit,
            "--config",
            cfg_path.as_posix(),
            "--json",
        ]
    )
    assert bad_refspec_rc == 2


def test_r3_producer_isolated_clone_memory_cap_retention_and_push_hooks(tmp_path: Path) -> None:
    contract, cfg_path = _configure_pr_series(tmp_path, name="r92_r3_master", with_profile=True)
    config = load_config(cfg_path)
    memory_repo = contract.memory_repo_path
    assert memory_repo is not None
    xdg = tmp_path / "xdg"
    _write_user_settings(xdg, master_full_check=True, memory_cap=8589934592)
    _setup_push_remotes_and_hooks(tmp_path, contract, memory_repo, config)

    hook_env = {
        "XDG_CONFIG_HOME": str(xdg),
        "AR_VERIFY_PYTHON": sys.executable,
        "AGENTS_REMEMBER_CONFIG": cfg_path.as_posix(),
    }
    _assert_unattested_and_fail_closed_pushes(tmp_path, contract, memory_repo, hook_env)

    admitted = load_repository_profile(
        REPOSITORY, contract.code_repo_path, Path("ci/certification-profile.json")
    )
    real_profile_digest = admitted.canonical.profileDigest
    real_selection_id = resolve_repository_profile_selection(
        admitted.canonical, purpose="closeout", mode="full"
    ).selectionId

    captured_calls: list[tuple[QualityGateTarget, QualityGatePlan, str]] = []
    manifest_bytes = json.dumps(
        {
            "schemaVersion": "quality-gate-manifest/v1",
            "reports": [{"path": f"{REPORT_DIRECTORY_NAME}/{TEST_RESULTS_REPORT_NAME}"}],
        }
    ).encode("utf-8")
    expected_manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

    def _fake_strict_gate(
        target: QualityGateTarget, *, diff_base: str, plan: QualityGatePlan, invocation: str
    ) -> dict[str, object]:
        captured_calls.append((target, plan, diff_base))
        assert target.code_worktree.resolve() != contract.code_repo_path.resolve()
        assert target.code_worktree.resolve() != contract.code_worktree.resolve()
        assert target.purpose == "closeout"
        assert plan.mode == "full"
        assert plan.memory_cap_bytes == 8589934592
        report_dir = target.worktree_group / REPORT_DIRECTORY_NAME
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / REPORT_SET_MANIFEST).write_bytes(manifest_bytes)
        (report_dir / "result.json").write_text('{"ok": true}\n', encoding="utf-8")
        (report_dir / TEST_RESULTS_REPORT_NAME).write_text('{"ok": true}\n', encoding="utf-8")
        return {
            "profileDigest": real_profile_digest,
            "profilePlanDigest": "c" * 64,
            "profileSelectionId": real_selection_id,
            "runtimeAuthorityDigest": "d" * 64,
        }

    fake_manifest = SimpleNamespace(result_decoder=SimpleNamespace(artifactPath="result.json"))
    with (
        patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}),
        patch(
            "agents_remember.worktrees.modules.quality.master_full_check.run_strict_code_quality_gate",
            side_effect=_fake_strict_gate,
        ),
        patch(
            "agents_remember.worktrees.modules.quality.master_full_check_attestation.load_published_quality_manifest",
            return_value=fake_manifest,
        ),
        patch(
            "agents_remember.worktrees.modules.quality.master_full_check_attestation.published_report_path_from_manifest",
            side_effect=lambda reports_dir, _m, artifact_path: reports_dir / artifact_path,
        ),
    ):
        rc = cli_master_full_check.main(
            [
                "--contract",
                contract.contract_path.as_posix(),
                "--config",
                cfg_path.as_posix(),
                "--json",
            ]
        )
        assert rc == 0
        assert len(captured_calls) == 1
        assert not captured_calls[0][0].code_worktree.exists()
        _assert_produced_attestation_and_cli_verifier(
            contract, config, cfg_path, expected_manifest_sha
        )

    _assert_real_push_profile_enforcement(contract, memory_repo, xdg, cfg_path)
    _assert_checkpoint_separation(contract, config, cfg_path, xdg, _fake_strict_gate)


def _assert_real_push_profile_enforcement(
    contract: WorktreeContract,
    memory_repo: Path,
    xdg: Path,
    cfg_path: Path,
) -> None:
    env_no_cfg = {
        "XDG_CONFIG_HOME": str(xdg),
        "AR_VERIFY_PYTHON": sys.executable,
        "AR_COORDINATION_ROOT": contract.coordination_root.as_posix(),
        "AGENTS_REMEMBER_CONFIG": "",
    }
    unconfigured = _run_push(contract.code_repo_path, contract.code_work_branch, env_no_cfg)
    assert unconfigured.returncode != 0
    assert MASTER_FULL_CHECK_UNCONFIGURED_CODE in unconfigured.stderr

    env_with_cfg = {
        "XDG_CONFIG_HOME": str(xdg),
        "AR_VERIFY_PYTHON": sys.executable,
        "AGENTS_REMEMBER_CONFIG": cfg_path.as_posix(),
    }
    code_push = _run_push(contract.code_repo_path, contract.code_work_branch, env_with_cfg)
    assert code_push.returncode == 0, code_push.stderr
    mem_push = _run_push(memory_repo, contract.memory_work_branch, env_with_cfg)
    assert mem_push.returncode == 0, mem_push.stderr

    # Profile drift after attestation must fail closed in verify_master_push.
    profile_file = contract.code_repo_path / "ci" / "certification-profile.json"
    orig_text = profile_file.read_text(encoding="utf-8")
    try:
        drifted = json.loads(orig_text)
        drifted["environments"][0]["timeoutSeconds"] = (
            int(drifted["environments"][0]["timeoutSeconds"]) + 60
        )
        parsed = RepositoryCertificationProfile.model_validate(drifted)
        drifted["profileDigest"] = repository_profile_digest(parsed)
        profile_file.write_text(json.dumps(drifted, indent=2) + "\n", encoding="utf-8")
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}):
            drift_rc = cli_verify_master_push.main(
                [
                    "--repo",
                    contract.code_repo_path.as_posix(),
                    "--branch",
                    contract.code_work_branch,
                    "--commit",
                    _git(contract.code_worktree, "rev-parse", "HEAD"),
                    "--config",
                    cfg_path.as_posix(),
                    "--json",
                ]
            )
            assert drift_rc == 2
    finally:
        profile_file.write_text(orig_text, encoding="utf-8")


def _assert_checkpoint_separation(
    contract: WorktreeContract,
    config: Any,
    cfg_path: Path,
    xdg: Path,
    fake_strict_gate: Any,
) -> None:
    master_in_prog = _master(identity="r92_r3_master", execution_nature="atomic").model_copy(
        update={
            "status": "inProgress",
            "subTasks": [
                SubTaskRef(
                    number="01",
                    name="Completed leaf",
                    file="01_done.json",
                    status="Completed",
                ),
                SubTaskRef(
                    number="02",
                    name="Planned leaf",
                    file="02_planned.json",
                    status="planning",
                ),
            ],
        }
    )
    write_task_doc(contract.task_root, master_in_prog)
    write_task_doc(
        contract.task_root,
        master_in_prog.model_copy(
            update={
                "kind": "subTask",
                "id": "02",
                "slug": "02_planned",
                "master": master_in_prog.id,
                "status": "planning",
                "subTasks": [],
                "executionNature": None,
                "executionGraph": None,
            }
        ),
    )
    fake_manifest = SimpleNamespace(result_decoder=SimpleNamespace(artifactPath="result.json"))
    with (
        patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}),
        patch(
            "agents_remember.worktrees.modules.quality.master_full_check.run_strict_code_quality_gate",
            side_effect=fake_strict_gate,
        ),
        patch(
            "agents_remember.worktrees.modules.quality.master_full_check_attestation.load_published_quality_manifest",
            return_value=fake_manifest,
        ),
        patch(
            "agents_remember.worktrees.modules.quality.master_full_check_attestation.published_report_path_from_manifest",
            side_effect=lambda reports_dir, _m, artifact_path: reports_dir / artifact_path,
        ),
    ):
        ckpt_rc = cli_master_full_check.main(
            [
                "--contract",
                contract.contract_path.as_posix(),
                "--intent",
                "checkpoint",
                "--config",
                cfg_path.as_posix(),
            ]
        )
        assert ckpt_rc == 0
        ckpt_preview = worktree_integrate_tool(
            config, contract_path=contract.contract_path.as_posix(), dry_run=True
        )
        assert ckpt_preview["ok"] is True
        assert ckpt_preview["releaseIntent"] == "checkpoint"


def _service_sidecar(src_rel: str, anchor: dict[str, Any]) -> str:
    return canonical_text(
        {
            "schema": "ar-onboarding-file/v1",
            "path": src_rel,
            "references": {},
            "realizes": [
                {
                    "id": "RLZ-000001",
                    "invariant": "INV-000001",
                    "anchor": anchor,
                    "role": "primary-authority",
                    "rationale": "canonical service realization",
                }
            ],
            "proves": [
                {
                    "id": "PRF-000001",
                    "invariant": "INV-000001",
                    "anchor": anchor,
                    "facet": "canonical service proof",
                }
            ],
        }
    )


def _worklist_entry_ids(worklist: dict[str, Any] | None) -> set[str]:
    assert worklist is not None
    return {
        entry["id"]
        for item in worklist["items"]
        for entry in item.get("facts", {}).get("entries", [])
    }


def _create_followup_leaf_contract(
    series_contract: WorktreeContract,
    *,
    base_code: str,
    base_mem: str,
) -> WorktreeContract:
    leaf_slug = "02_followup"
    master_doc = _master(identity=series_contract.task_name, execution_nature="atomic").model_copy(
        update={
            "status": "inProgress",
            "subTasks": [
                SubTaskRef(
                    number="02",
                    name="Follow-up leaf",
                    file=f"{leaf_slug}.json",
                    status="inProgress",
                )
            ],
        }
    )
    write_task_doc(series_contract.task_root, master_doc)
    leaf_doc_path, _ = write_task_doc(
        series_contract.task_root,
        master_doc.model_copy(
            update={
                "kind": "subTask",
                "id": "02",
                "slug": leaf_slug,
                "master": master_doc.id,
                "status": "inProgress",
                "subTasks": [],
                "executionNature": None,
                "executionGraph": None,
            }
        ),
    )
    leaf_group = series_contract.worktree_group.parent / f"{leaf_slug}-ar"
    leaf_code_wt = leaf_group / leaf_slug
    leaf_mem_wt = leaf_group / f"memory-{leaf_slug}"
    leaf_group.mkdir(parents=True, exist_ok=True)
    _git(
        series_contract.code_repo_path,
        "worktree",
        "add",
        "-b",
        f"ar/{leaf_slug}",
        leaf_code_wt.as_posix(),
        base_code,
    )
    assert series_contract.memory_repo_path is not None
    _git(
        series_contract.memory_repo_path,
        "worktree",
        "add",
        "-b",
        f"ar/{leaf_slug}",
        leaf_mem_wt.as_posix(),
        base_mem,
    )
    leaf_path = leaf_enclosure_path(series_contract.task_root, "02")
    leaf_path.parent.mkdir(parents=True, exist_ok=True)
    leaf_contract = replace(
        series_contract,
        contract_path=leaf_path,
        parent_contract_path=series_contract.contract_path,
        task_artifact=leaf_doc_path,
        kind="leaf",
        leaf_id="02",
        worktree_group=leaf_group,
        code_worktree=leaf_code_wt,
        memory_worktree=leaf_mem_wt,
        code_source_branch=series_contract.code_work_branch,
        memory_source_branch=series_contract.memory_work_branch,
        code_work_branch=f"ar/{leaf_slug}",
        memory_work_branch=f"ar/{leaf_slug}",
        code_base_commit=base_code,
        memory_base_commit=base_mem,
        closeout_status="not-started",
        integration_status="not-started",
    )
    write_contract(leaf_path, leaf_contract)
    return load_contract(leaf_path)


def test_r4_sync_rlz_prf_debt_propagation_and_followup_leaf_worklist(tmp_path: Path) -> None:
    fixture = SyncFixture(tmp_path, source_branch="main")
    code_repo = fixture.code_repo
    mem_repo = fixture.memory_repo

    src_rel = "src/service.py"
    src_v1 = "def compute():\n    return 1\n"
    code_c1 = commit(code_repo, {src_rel: src_v1}, "add service v1")
    mem_v2_base = commit(
        mem_repo,
        {LAYOUT_MARKER_PATH: LAYOUT_MARKER_TEXT},
        "enable v2 memory layout on main",
    )
    _git(fixture.contract.code_worktree, "merge", "--no-edit", code_c1)
    assert fixture.contract.memory_worktree is not None
    _git(fixture.contract.memory_worktree, "merge", "--no-edit", mem_v2_base)

    anchor_v1 = anchor_at(
        code_repo, src_rel, {"kind": "line_range", "start": 1, "end": 2}, src_v1.encode("utf-8")
    )
    commit(
        fixture.contract.memory_worktree,
        {
            "knowledge/invariants/INV-000001-service.json": invariant(
                "INV-000001", "service returns canonical value"
            ),
            file_sidecar_path(src_rel): _service_sidecar(src_rel, anchor_v1),
        },
        "add knowledge for service v1 on task branch",
    )
    src_v2 = "def compute():\n    return 999\n"
    commit(code_repo, {src_rel: src_v2}, "change service v2")
    commit(mem_repo, {"docs/upstream-note.md": "# upstream\n"}, "upstream memory note")

    synced = fixture.sync(memory_sync_choice="merge-memory")
    assert synced.payload["state"] == "synced", synced.payload
    debt = synced.payload.get("memoryRepairDebt")
    assert isinstance(debt, dict), synced.payload
    stale_ids = {item["entryId"] for item in debt.get("staleEntries", [])}
    assert {"RLZ-000001", "PRF-000001"}.issubset(stale_ids)

    sidecar_data = read_sync_stale_entries(fixture.contract.contract_path)
    assert sidecar_data is not None
    assert sync_stale_entries_path(fixture.contract).is_file()
    assert not (fixture.contract.contract_path.parent / SYNC_STALE_ENTRIES_FILENAME).exists()
    assert src_rel in sidecar_data["staleEntryPaths"]

    noop_sync = fixture.sync(memory_sync_choice="merge-memory")
    assert noop_sync.payload["state"] == "already-current", noop_sync.payload
    sidecar_after_noop = read_sync_stale_entries(fixture.contract.contract_path)
    assert sidecar_after_noop is not None
    assert src_rel in sidecar_after_noop["staleEntryPaths"]

    base_code = _git(fixture.contract.code_worktree, "rev-parse", "HEAD")
    base_mem = _git(fixture.contract.memory_worktree, "rev-parse", "HEAD")
    leaf_contract = _create_followup_leaf_contract(
        fixture.contract, base_code=base_code, base_mem=base_mem
    )
    (leaf_contract.code_worktree / "src").mkdir(parents=True, exist_ok=True)
    (leaf_contract.code_worktree / "src" / "unrelated_leaf.py").write_text(
        "X = 1\n", encoding="utf-8"
    )
    worklist = leaf_worklist(leaf_contract, persist=False)
    assert {"RLZ-000001", "PRF-000001"}.issubset(_worklist_entry_ids(worklist)), worklist

    anchor_v2 = anchor_at(
        code_repo, src_rel, {"kind": "line_range", "start": 1, "end": 2}, src_v2.encode("utf-8")
    )
    repaired_mem = commit(
        fixture.contract.memory_worktree,
        {file_sidecar_path(src_rel): _service_sidecar(src_rel, anchor_v2)},
        "re-anchor service v2",
    )
    assert leaf_contract.memory_worktree is not None
    _git(leaf_contract.memory_worktree, "merge", "--ff-only", repaired_mem)
    repaired_leaf = replace(leaf_contract, memory_base_commit=repaired_mem)
    write_contract(repaired_leaf.contract_path, repaired_leaf)
    pruned = leaf_worklist(load_contract(repaired_leaf.contract_path), persist=False)
    assert not ({"RLZ-000001", "PRF-000001"} & _worklist_entry_ids(pruned))


def test_r5_unpushed_default_branch_sync_guard_real_git(tmp_path: Path) -> None:
    fixture = SyncFixture(tmp_path, source_branch="main")
    code_bare = tmp_path / "code-origin.git"
    mem_bare = tmp_path / "mem-origin.git"
    _git(tmp_path, "init", "--bare", code_bare.as_posix())
    _git(tmp_path, "init", "--bare", mem_bare.as_posix())

    _git(fixture.code_repo, "remote", "add", "origin", code_bare.as_posix())
    _git(fixture.memory_repo, "remote", "add", "origin", mem_bare.as_posix())
    _git(fixture.code_repo, "push", "-u", "origin", "main")
    _git(fixture.memory_repo, "push", "-u", "origin", "main")

    # 1. Local ahead-only commit on code main -> refuses on BOTH contract-line and repository-default.
    commit(fixture.code_repo, {"src/unpushed.py": "A = 1\n"}, "local unpushed code")
    for source_choice in (None, "repository-default"):
        res = fixture.sync(sync_source=source_choice, dry_run=True)  # type: ignore[arg-type]
        assert res.returncode == 2, (source_choice, res.payload)
        assert res.payload["state"] == "sync-source-unpushed"
        assert res.payload["code"] == "sync-source-unpushed"

    # 2. Real-Git divergence (1 ahead + 1 behind origin/main) -> still refuses both sync sources.
    peer_clone = tmp_path / "peer-code-clone"
    _git(tmp_path, "clone", "-b", "main", code_bare.as_posix(), peer_clone.as_posix())
    _git(peer_clone, "config", "user.email", "peer@example.invalid")
    _git(peer_clone, "config", "user.name", "Peer")
    commit(peer_clone, {"src/upstream_peer.py": "PEER = 1\n"}, "upstream peer commit")
    _git(peer_clone, "push", "origin", "main")
    _git(fixture.code_repo, "fetch", "origin")
    ahead_behind_counts = _git(
        fixture.code_repo, "rev-list", "--left-right", "--count", "main...origin/main"
    ).split()
    assert ahead_behind_counts == ["1", "1"], ahead_behind_counts
    for source_choice in (None, "repository-default"):
        res_div = fixture.sync(sync_source=source_choice, dry_run=True)  # type: ignore[arg-type]
        assert res_div.returncode == 2, (source_choice, res_div.payload)
        assert res_div.payload["state"] == "sync-source-unpushed"
        assert res_div.payload["code"] == "sync-source-unpushed"

    # 3. Reconcile & push code main, add local unpushed commit on memory main -> still refuses.
    _git(fixture.code_repo, "merge", "--no-edit", "origin/main")
    _git(fixture.code_repo, "push", "origin", "main")
    commit(fixture.memory_repo, {"onboarding/local_only.md": "# unpushed\n"}, "local unpushed mem")
    res_mem = fixture.sync(sync_source="repository-default", dry_run=True)
    assert res_mem.returncode == 2
    assert res_mem.payload["state"] == "sync-source-unpushed"

    # 4. Push memory main -> now sync succeeds.
    _git(fixture.memory_repo, "push", "origin", "main")
    res_ok = fixture.sync(sync_source="repository-default", memory_sync_choice="merge-memory")
    assert res_ok.returncode == 0, res_ok.payload
    assert res_ok.payload["state"] == "synced"


def _prepare_r95_two_pass_series(
    tmp_path: Path, src_rel: str
) -> tuple[WorktreeContract, Any, str, str]:
    fixture = QueueFixture(tmp_path / "w", atomic_b=True, memory_mode="external")
    contract = load_contract(fixture.tasks / "master-b" / "series-contract.md")
    config = load_config(fixture.config_path)

    src_v1 = "def compute():\n    return 1\n"
    _git(fixture.code, "switch", "-q", contract.code_work_branch)
    code_c1 = commit(fixture.code, {src_rel: src_v1}, "add service v1 on series branch")
    anchor_v1 = anchor_at(
        fixture.code,
        src_rel,
        {"kind": "line_range", "start": 1, "end": 2},
        src_v1.encode("utf-8"),
    )
    _git(fixture.code, "switch", "-q", "main")
    _git(fixture.code, "merge", "--ff-only", code_c1)
    _git(fixture.memory, "switch", "-q", contract.memory_work_branch)
    commit(
        fixture.memory,
        {
            "knowledge/invariants/INV-000001-service.json": invariant(
                "INV-000001", "service returns canonical value"
            ),
            f"onboarding/{src_rel}.md": "# service\n",
            file_sidecar_path(src_rel): _service_sidecar(src_rel, anchor_v1),
        },
        "add service v1 knowledge on series branch",
    )
    _git(fixture.memory, "switch", "-q", "main")

    # Advance main and super on both code (staling RLZ-000001/PRF-000001) and memory.
    code_tip = commit(
        fixture.code,
        {src_rel: "def compute():\n    return 999\n"},
        "update service v2 on main",
    )
    _git(fixture.code, "branch", "-f", "super", code_tip)
    mem_tip = commit(
        fixture.memory,
        {"docs/upstream-r95.md": "# upstream\n"},
        "advance memory main",
    )
    _git(fixture.memory, "branch", "-f", "super", mem_tip)
    return load_contract(contract.contract_path), config, code_tip, mem_tip


def test_r95_reconciling_repository_default_sync_two_pass_answer_projection(
    tmp_path: Path,
) -> None:
    src_rel = "src/service.py"
    before, config, code_tip, mem_tip = _prepare_r95_two_pass_series(tmp_path, src_rel)
    contract_path = before.contract_path

    # Pass 1: repository-default sync keeps contract bases unchanged -> reconciling ok=False + dict code.
    pass1_raw = worktree_sync_tool(
        config,
        contract_path=contract_path.as_posix(),
        memory_sync_choice="merge-memory",
        resolution=SyncResolutionInput(source="repository-default"),
        dry_run=False,
    )
    projected1 = project_landing_answer("worktree_sync", pass1_raw)
    assert projected1 is not None and projected1["ok"] is False, projected1
    assert projected1["state"] == "atomic-series-source-pair-incomplete", projected1
    assert isinstance(projected1.get("code"), dict), projected1
    assert projected1["nextTool"] == "worktree_sync"
    next_args = projected1["nextArgs"]
    assert isinstance(next_args, dict)
    assert next_args["contract_path"] == contract_path.as_posix()
    assert next_args["dry_run"] is False and "sync_source" not in next_args
    debt = projected1.get("memoryRepairDebt")
    assert isinstance(debt, dict), projected1
    expected_debt_ids = {"RLZ-000001", "PRF-000001"}
    assert expected_debt_ids.issubset({item["entryId"] for item in debt.get("staleEntries", [])})

    # Full MCP boundary completion (both with debt and uncut without debt) never raises TypeError.
    pass1_answer = complete_tool_response("worktree_sync", pass1_raw, config=config)
    assert pass1_answer["ok"] is False, pass1_answer
    assert pass1_answer["state"] == "atomic-series-source-pair-incomplete", pass1_answer
    assert pass1_answer["nextTool"] == "worktree_sync"
    logged_pass1 = json.loads(Path(str(pass1_answer["log"])).read_text(encoding="utf-8"))
    assert isinstance(logged_pass1.get("code"), dict) and logged_pass1["nextArgs"] == next_args
    uncut_pass1 = complete_tool_response(
        "worktree_sync",
        {k: v for k, v in pass1_raw.items() if k != "memoryRepairDebt"},
        config=config,
    )
    assert uncut_pass1["ok"] is False and isinstance(uncut_pass1.get("code"), dict), uncut_pass1
    assert uncut_pass1["nextArgs"] == next_args

    mid = load_contract(contract_path)
    assert (mid.code_base_commit, mid.memory_base_commit) == (
        before.code_base_commit,
        before.memory_base_commit,
    )
    mid_sidecar = read_sync_stale_entries(contract_path)
    assert mid_sidecar is not None and src_rel in mid_sidecar["staleEntryPaths"]

    # Pass 2: execute Pass 1's exact retry guidance -> active atomic-series state, zero lost debt.
    pass2_raw = worktree_sync_tool(
        config,
        contract_path=str(next_args["contract_path"]),
        memory_sync_choice=next_args.get("memory_sync_choice"),
        dry_run=bool(next_args.get("dry_run", False)),
    )
    pass2_answer = complete_tool_response("worktree_sync", pass2_raw, config=config)
    assert pass2_answer["ok"] is True, pass2_answer
    assert pass2_answer["state"] in {"synced", "already-current"}, pass2_answer
    assert pass2_raw["atomicSeriesActivation"]["state"] == "active", pass2_raw

    after = load_contract(contract_path)
    assert observe_atomic_series(after).state == "active"
    assert (after.code_base_commit, after.memory_base_commit) == (code_tip, mem_tip)
    after_sidecar = read_sync_stale_entries(contract_path)
    assert after_sidecar is not None
    assert expected_debt_ids.issubset({item["entryId"] for item in after_sidecar["entries"]})
