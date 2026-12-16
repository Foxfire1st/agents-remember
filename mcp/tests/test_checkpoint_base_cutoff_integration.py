"""End-to-end integration tests for checkpoint upstream-verified base cutoff B (L97-R1, L97-R2, L97-R3)."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from unittest.mock import patch

import pytest
from agents_remember.application.worktree_services import build_default_worktree_services
from agents_remember.application.worktree_tools import worktree_integrate_tool
from agents_remember.certification.repository_profiles import (
    load_repository_profile,
    resolve_repository_profile_selection,
)
from agents_remember.cli import master_full_check as cli_master_full_check
from agents_remember.cli import verify_master_push as cli_verify_master_push
from agents_remember.kernel.memory_init import LAYOUT_MARKER_TEXT
from agents_remember.kernel.primitives.runtime_config import load_config
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from agents_remember.tasks import SubTaskRef, write_task_doc
from agents_remember.worktrees import services as wt_services
from agents_remember.worktrees.integration.integration_ref_transaction import (
    IntegratedCommits,
    IntegrationSources,
)
from agents_remember.worktrees.modules.args import WorktreeArgs
from agents_remember.worktrees.modules.integration_gate import integration_gate_check
from agents_remember.worktrees.modules.quality.gate import (
    REPORT_DIRECTORY_NAME,
    TEST_RESULTS_REPORT_NAME,
    QualityGatePlan,
    QualityGateTarget,
)
from agents_remember.worktrees.modules.quality.published_manifest import REPORT_SET_MANIFEST
from agents_remember.worktrees.modules.record_landing import record_landing_result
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
from test_master_full_check_and_sync_debt_integration import (
    _git,
    _snapshot_tree_mtimes,
    _write_pr_settings_and_adopt,
    _write_user_settings,
)
from test_task_execution_topology import REPOSITORY, _master
from test_worktree_support import init_repo

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _bind_services() -> Iterator[None]:
    wt_services.bind_worktree_services(build_default_worktree_services())
    yield
    wt_services.reset_worktree_services()


def _commit_files(repo: Path, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _write_leaf_enclosure(
    series: WorktreeContract,
    *,
    leaf_id: str,
    code_pair: tuple[str, str],
    mem_pair: tuple[str, str],
) -> None:
    leaf_path = leaf_enclosure_path(series.task_root, leaf_id)
    leaf_path.parent.mkdir(parents=True, exist_ok=True)
    write_contract(
        leaf_path,
        replace(
            series,
            contract_path=leaf_path,
            parent_contract_path=series.contract_path,
            kind="leaf",
            leaf_id=leaf_id,
            code_source_branch=series.code_work_branch,
            memory_source_branch=series.memory_work_branch,
            code_work_branch=f"ar/{series.task_name}-{leaf_id}",
            memory_work_branch=f"ar/{series.task_name}-{leaf_id}",
            code_base_commit=code_pair[0],
            memory_base_commit=mem_pair[0],
            code_commit=code_pair[1],
            memory_content_commit=mem_pair[1],
            closeout_status="completed",
            integration_status="completed",
            cleanup="completed",
            integrated_code_commit=code_pair[1],
            integrated_memory_content_commit=mem_pair[1],
            sync_log=(),
        ),
    )


def _write_rolling_master_docs(
    task_root: Path,
    *,
    name: str,
    include_planned: bool,
) -> None:
    task_root.mkdir(parents=True, exist_ok=True)
    specs: list[tuple[str, str, str, Literal["Completed", "planning"]]] = [
        ("09", "09_hist", "Historical L9", "Completed"),
        ("10", "10_reopened", "Reopened L10", "Completed"),
        ("11", "11_hist", "Historical L11", "Completed"),
        ("94", "94_new", "New L94", "Completed"),
    ]
    if include_planned:
        specs.append(("98", "98_planned", "Planned L98", "planning"))
    master_doc = _master(identity=name, execution_nature="atomic").model_copy(
        update={
            "status": "inProgress" if include_planned else "Completed",
            "subTasks": [
                SubTaskRef(number=num, name=title, file=f"{slug}.json", status=status)
                for num, slug, title, status in specs
            ],
        }
    )
    write_task_doc(task_root, master_doc)
    for num, slug, _title, status in specs:
        write_task_doc(
            task_root,
            master_doc.model_copy(
                update={
                    "kind": "subTask",
                    "id": num,
                    "slug": slug,
                    "master": master_doc.id,
                    "status": status,
                    "subTasks": [],
                    "executionNature": None,
                    "executionGraph": None,
                }
            ),
        )


def _init_reopened_l10_repos(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    coord, workspace = tmp_path / "coord", tmp_path / "ws"
    code_repo = workspace / REPOSITORY
    mem_repo = coord / "memory-repos" / f"ar-{REPOSITORY}"
    code_repo.mkdir(parents=True, exist_ok=True)
    mem_repo.mkdir(parents=True, exist_ok=True)
    c_m0 = init_repo(code_repo)
    _git(code_repo, "config", "agents-remember.defaultBranch", "main")
    init_repo(mem_repo)
    _git(mem_repo, "config", "agents-remember.defaultBranch", "main")
    m_m0 = _commit_files(
        mem_repo,
        {
            "system/settings.json": json.dumps(
                {"version": 2, "landing": {"workflow": "pull-request"}}
            ),
            LAYOUT_MARKER_PATH: LAYOUT_MARKER_TEXT,
        },
        "enable pull-request landing workflow and v2 layout",
    )
    # Historical commits on main (and origin/main): leaf 09 -> vanished first landing -> leaf 11 -> re-landed tip = B.
    c_l9 = _commit_files(code_repo, {"docs/l9.txt": "l9\n"}, "L9 code")
    m_l9 = _commit_files(mem_repo, {"notes/l9.md": "# L9\n"}, "L9 mem")
    c_l10_v1 = _commit_files(code_repo, {"docs/l10a.txt": "l10 v1\n"}, "L10 v1 code")
    m_l10_v1 = _commit_files(mem_repo, {"notes/l10a.md": "# L10 v1\n"}, "L10 v1 mem")
    c_l11 = _commit_files(code_repo, {"docs/l11.txt": "l11\n"}, "L11 code")
    m_l11 = _commit_files(mem_repo, {"notes/l11.md": "# L11\n"}, "L11 mem")
    c_b = _commit_files(code_repo, {"docs/l10b.txt": "l10 v2\n"}, "L10 v2 code")
    m_b = _commit_files(mem_repo, {"notes/l10b.md": "# L10 v2\n"}, "L10 v2 mem")

    for repo, bare_name in ((code_repo, "code-origin.git"), (mem_repo, "mem-origin.git")):
        bare = tmp_path / bare_name
        _git(tmp_path, "init", "--bare", bare.as_posix())
        _git(repo, "remote", "add", "origin", bare.as_posix())
        _git(repo, "push", "-u", "origin", "main")

    hist = {
        "c_m0": c_m0,
        "m_m0": m_m0,
        "c_l9": c_l9,
        "m_l9": m_l9,
        "c_l10_v1": c_l10_v1,
        "m_l10_v1": m_l10_v1,
        "c_l11": c_l11,
        "m_l11": m_l11,
        "c_b": c_b,
        "m_b": m_b,
    }
    return code_repo, mem_repo, hist


def _setup_reopened_l10_master(
    tmp_path: Path, *, name: str = "r97_rolling_master"
) -> tuple[WorktreeContract, Path, dict[str, str]]:
    coord, workspace = tmp_path / "coord", tmp_path / "ws"
    code_repo, mem_repo, h = _init_reopened_l10_repos(tmp_path)
    c_b, m_b = h["c_b"], h["m_b"]

    _git(code_repo, "branch", f"ar/{name}", c_b)
    _git(mem_repo, "branch", f"ar/{name}", m_b)
    base_contract = default_series_contract(
        ContractTask(
            name=name,
            repo_name=REPOSITORY,
            coordination_root=coord,
            workflow_kind="light-task",
            memory_mode="external",
        ),
        code=RepoBranchPlan(
            repo_path=code_repo, source_branch="main", work_branch=f"ar/{name}", base_commit=c_b
        ),
        memory=RepoBranchPlan(
            repo_path=mem_repo, source_branch="main", work_branch=f"ar/{name}", base_commit=m_b
        ),
    )
    code_wt = base_contract.worktree_group / name
    mem_wt = base_contract.worktree_group / f"memory-{name}"
    base_contract.worktree_group.mkdir(parents=True, exist_ok=True)
    _git(code_repo, "worktree", "add", code_wt.as_posix(), base_contract.code_work_branch)
    _git(mem_repo, "worktree", "add", mem_wt.as_posix(), base_contract.memory_work_branch)

    # New pending leaf lands cleanly above B on ar/<name> (non-code doc so worklist is clean).
    c_l94 = _commit_files(code_wt, {"notes/l94.txt": "new leaf 94\n"}, "L94 code")
    m_l94 = _commit_files(mem_wt, {"notes/l94.md": "# L94\n"}, "L94 mem")

    _write_rolling_master_docs(base_contract.task_root, name=name, include_planned=True)
    scratch_rec = record_for(base_contract)
    series_written = replace(
        base_contract,
        code_worktree=code_wt,
        memory_worktree=mem_wt,
        code_commit=c_l94,
        memory_content_commit=m_l94,
        cleanup="pending",
        closeout_status="not-started",
        integration_status="not-started",
        outside_scratch_root=scratch_rec.root.as_posix(),
        outside_scratch_generation=scratch_rec.generation,
        outside_scratch_marker_sha256=scratch_rec.marker_sha256,
        sync_log=(
            {
                "codeBaseFrom": h["c_m0"],
                "codeBaseTo": c_b,
                "memoryBaseFrom": h["m_m0"],
                "memoryBaseTo": m_b,
                "codeHeadTo": c_b,
                "memoryHeadTo": m_b,
            },
        ),
    )
    write_contract(base_contract.contract_path, series_written)
    loaded = load_contract(base_contract.contract_path)
    _write_leaf_enclosure(
        loaded, leaf_id="09", code_pair=(h["c_m0"], h["c_l9"]), mem_pair=(h["m_m0"], h["m_l9"])
    )
    _write_leaf_enclosure(
        loaded,
        leaf_id="11",
        code_pair=(h["c_l10_v1"], h["c_l11"]),
        mem_pair=(h["m_l10_v1"], h["m_l11"]),
    )
    _write_leaf_enclosure(
        loaded, leaf_id="10", code_pair=(h["c_l11"], c_b), mem_pair=(h["m_l11"], m_b)
    )
    _write_leaf_enclosure(loaded, leaf_id="94", code_pair=(c_b, c_l94), mem_pair=(m_b, m_l94))

    adopted, cfg_path = _write_pr_settings_and_adopt(
        tmp_path, loaded, coord=coord, workspace=workspace, with_profile=True
    )
    commits = {"c_l10_v1": h["c_l10_v1"], "c_b": c_b, "m_b": m_b, "c_l94": c_l94, "m_l94": m_l94}
    return adopted, cfg_path, commits


def _assert_producer_preview_push_and_final(
    contract: WorktreeContract,
    cfg_path: Path,
    commits: dict[str, str],
    expected_sha: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = load_config(cfg_path)
    rc_ckpt = cli_master_full_check.main(
        [
            "--contract",
            contract.contract_path.as_posix(),
            "--intent",
            "checkpoint",
            "--config",
            cfg_path.as_posix(),
            "--json",
        ]
    )
    assert rc_ckpt == 0, capsys.readouterr()
    out_ckpt = json.loads(capsys.readouterr().out)
    assert out_ckpt["ok"] is True
    assert out_ckpt["releaseIntent"] == "checkpoint"
    att_data = json.loads(Path(out_ckpt["attestationPath"]).read_text(encoding="utf-8"))
    assert att_data["retainedManifestSha256"] == expected_sha

    watch_roots = [contract.contract_path.parent, contract.worktree_group]
    before_snap = _snapshot_tree_mtimes(watch_roots)
    preview = worktree_integrate_tool(
        config, contract_path=contract.contract_path.as_posix(), dry_run=True
    )
    assert _snapshot_tree_mtimes(watch_roots) == before_snap
    assert preview["ok"] is True, preview
    assert preview["releaseIntent"] == "checkpoint"
    assert preview["knowledgeGate"] == {"state": "pass"}
    assert preview["masterFullCheck"]["state"] == "passed"

    for repo_path, branch, tip in (
        (contract.code_repo_path, contract.code_work_branch, commits["c_l94"]),
        (contract.memory_repo_path, contract.memory_work_branch, commits["m_l94"]),
    ):
        assert repo_path is not None
        rc_push = cli_verify_master_push.main(
            [
                "--repo",
                repo_path.as_posix(),
                "--branch",
                branch,
                "--commit",
                tip,
                "--config",
                cfg_path.as_posix(),
                "--json",
            ]
        )
        assert rc_push == 0, capsys.readouterr()
        capsys.readouterr()

    _write_rolling_master_docs(contract.task_root, name=contract.task_name, include_planned=False)
    rc_final = cli_master_full_check.main(
        [
            "--contract",
            contract.contract_path.as_posix(),
            "--intent",
            "final",
            "--config",
            cfg_path.as_posix(),
            "--json",
        ]
    )
    assert rc_final == 2
    final_out = json.loads(capsys.readouterr().out)
    assert final_out["ok"] is False
    assert commits["c_l10_v1"] in str(final_out.get("error", ""))
    _write_rolling_master_docs(contract.task_root, name=contract.task_name, include_planned=True)


def _assert_gate_and_record_landing(contract: WorktreeContract, commits: dict[str, str]) -> None:
    commits_pair = IntegratedCommits(code=commits["c_l94"], memory_content=commits["m_l94"])
    sources = IntegrationSources(
        current_code_source=commits["c_b"],
        current_memory_source=commits["m_b"],
        code_replay_required=False,
        memory_replay_required=False,
    )
    gate_args = WorktreeArgs(contract_path=contract.contract_path, dry_run=True)
    blocked_ckpt, _ = integration_gate_check(
        contract, gate_args, commits_pair, sources, operation="worktree_checkpoint_landing"
    )
    assert blocked_ckpt is None, blocked_ckpt
    _write_rolling_master_docs(contract.task_root, name=contract.task_name, include_planned=False)
    blocked_final, _ = integration_gate_check(
        contract, gate_args, commits_pair, sources, operation="worktree_integrate"
    )
    assert blocked_final is not None
    assert commits["c_l10_v1"] in str(blocked_final.payload.get("detail", ""))
    _write_rolling_master_docs(contract.task_root, name=contract.task_name, include_planned=True)

    assert contract.memory_repo_path is not None
    for repo, tip in (
        (contract.code_repo_path, commits["c_l94"]),
        (contract.memory_repo_path, commits["m_l94"]),
    ):
        _git(repo, "checkout", "main")
        _git(repo, "merge", "--ff-only", tip)
        _git(repo, "push", "origin", "main")

    rec_final = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            landed_code_commit=commits["c_l94"],
            landed_memory_content_commit=commits["m_l94"],
            dry_run=True,
            checkpoint=False,
        )
    )
    assert rec_final.returncode == 2, rec_final.payload
    assert commits["c_l10_v1"] in str(rec_final.payload.get("detail", ""))

    rec_ckpt_dry = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            landed_code_commit=commits["c_l94"],
            landed_memory_content_commit=commits["m_l94"],
            dry_run=True,
            checkpoint=True,
        )
    )
    assert rec_ckpt_dry.returncode == 0, rec_ckpt_dry.payload
    assert rec_ckpt_dry.payload["state"] == "would-record"

    rec_ckpt_apply = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            landed_code_commit=commits["c_l94"],
            landed_memory_content_commit=commits["m_l94"],
            dry_run=False,
            approved=True,
            checkpoint=True,
        )
    )
    assert rec_ckpt_apply.returncode == 0, rec_ckpt_apply.payload
    assert rec_ckpt_apply.payload["state"] == "checkpointed"
    reloaded = load_contract(contract.contract_path)
    assert reloaded.integration_status == "checkpointed"
    assert reloaded.integrated_code_commit == commits["c_l94"]
    assert reloaded.integrated_memory_content_commit == commits["m_l94"]


def test_r97_checkpoint_producer_preview_push_gate_and_record_landing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Proves checkpoint base cutoff end to end across producer, preview, push verifier, gate, and record_landing (L97-R1, L97-R2, L97-R3)."""

    contract, cfg_path, commits = _setup_reopened_l10_master(tmp_path)
    xdg = tmp_path / "xdg"
    _write_user_settings(xdg, master_full_check=True)
    admitted = load_repository_profile(
        REPOSITORY, contract.code_repo_path, Path("ci/certification-profile.json")
    )
    real_digest = admitted.canonical.profileDigest
    real_sel = resolve_repository_profile_selection(
        admitted.canonical, purpose="closeout", mode="full"
    ).selectionId
    manifest_bytes = json.dumps(
        {
            "schemaVersion": "quality-gate-manifest/v1",
            "reports": [{"path": f"{REPORT_DIRECTORY_NAME}/{TEST_RESULTS_REPORT_NAME}"}],
        }
    ).encode("utf-8")
    expected_sha = hashlib.sha256(manifest_bytes).hexdigest()

    def _fake_strict_gate(
        target: QualityGateTarget, *, diff_base: str, plan: QualityGatePlan, invocation: str
    ) -> dict[str, object]:
        report_dir = target.worktree_group / REPORT_DIRECTORY_NAME
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / REPORT_SET_MANIFEST).write_bytes(manifest_bytes)
        (report_dir / "result.json").write_text('{"ok": true}\n', encoding="utf-8")
        (report_dir / TEST_RESULTS_REPORT_NAME).write_text('{"ok": true}\n', encoding="utf-8")
        return {
            "profileDigest": real_digest,
            "profilePlanDigest": "c" * 64,
            "profileSelectionId": real_sel,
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
        _assert_producer_preview_push_and_final(contract, cfg_path, commits, expected_sha, capsys)
    _assert_gate_and_record_landing(contract, commits)
