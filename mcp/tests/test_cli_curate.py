"""CLI proofs for ``agents-remember curate``: registration, wiring, refusals and exit codes.

Every case runs in the worktree's own interpreter against temporary settings and contracts.
No model backend is called: the pipeline entry point is replaced where the test needs its
arguments, and every refusal happens before a backend exists.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

MCP_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(MCP_SRC))

from _user_settings_guard import user_settings_path_for_write
from agents_remember.application.curation_pipeline import lease as curation_lease
from agents_remember.application.curation_pipeline.backends.openai_compat import (
    OpenAICompatBackend,
)
from agents_remember.application.curation_pipeline.config import PipelineConfig
from agents_remember.application.curation_pipeline.orchestrator import CurationRunResult
from agents_remember.cli import __main__ as cli
from agents_remember.cli import curate
from agents_remember.errors import CurationBackendError
from agents_remember.kernel.worktree_service_binding import worktree_services
from agents_remember.worktrees.worktree_contract import (
    ContractTask,
    LeafIdentity,
    RepoBranchPlan,
    default_contract,
    write_contract,
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(repo), "GIT_CONFIG_NOSYSTEM": "1"},
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"
    return proc.stdout.strip()


def _init_repo_with_default_branch(path: Path, filename: str, content: str) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "Fixture")
    _write(path / filename, content)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")
    head = _git(path, "rev-parse", "HEAD")
    _git(path, "update-ref", "refs/remotes/origin/main", head)
    _git(path, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    _git(path, "config", "agents-remember.defaultBranch", "main")
    return head


def _leaf_world(tmp_path: Path, *, repo_name: str = "my-repo") -> tuple[Path, Path, Path, Path]:
    """Create registered code/memory repos, linked leaf worktrees, settings, and leaf contract."""
    coord = tmp_path / "coordination"
    workspace = tmp_path / "workspace"
    code_repo = workspace / repo_name
    mem_repo = coord / "memory-repos" / f"ar-{repo_name}"
    workspace.mkdir(parents=True, exist_ok=True)
    code_base = _init_repo_with_default_branch(code_repo, "README.md", "# code\n")
    mem_base = _init_repo_with_default_branch(
        mem_repo,
        "knowledge/layout.json",
        json.dumps({"conversion": "1", "schema": "ar-memory-layout/v2"}) + "\n",
    )
    settings_path = _write(
        tmp_path / "settings.json",
        json.dumps(
            {
                "coordinationRoot": coord.as_posix(),
                "workspaceRoot": workspace.as_posix(),
                "repositories": {
                    repo_name: {
                        "path": code_repo.as_posix(),
                        "memoryRoot": mem_repo.as_posix(),
                    }
                },
            }
        ),
    )
    ctask = ContractTask(
        coordination_root=coord,
        repo_name=repo_name,
        name="261210_tmp",
        workflow_kind="light-task",
        memory_mode="external",
    )
    leaf = LeafIdentity("01_leaf", "261210-GPT-L1", "lifecycle-fixture")
    contract = default_contract(
        ctask,
        leaf=leaf,
        code=RepoBranchPlan(code_repo, "main", "ar/tmp-code", code_base),
        memory=RepoBranchPlan(mem_repo, "main", "ar/tmp-mem", mem_base),
    )
    assert contract.memory_worktree is not None
    contract.code_worktree.parent.mkdir(parents=True, exist_ok=True)
    _git(
        code_repo, "worktree", "add", "-q", "-b", "ar/tmp-code", str(contract.code_worktree), "main"
    )
    _git(
        mem_repo,
        "worktree",
        "add",
        "-q",
        "-b",
        "ar/tmp-mem",
        str(contract.memory_worktree),
        "main",
    )
    contract.contract_path.parent.mkdir(parents=True, exist_ok=True)
    write_contract(contract.contract_path, contract)
    return settings_path, contract.contract_path, contract.code_worktree, contract.memory_worktree


def _settings(tmp_path: Path) -> Path:
    coordination = tmp_path / "coordination"
    workspace = tmp_path / "workspace"
    for directory in (coordination, workspace):
        directory.mkdir(parents=True, exist_ok=True)
    settings: dict[str, Any] = {
        "coordinationRoot": coordination.as_posix(),
        "workspaceRoot": workspace.as_posix(),
        "repositories": {"my-repo": {}},
    }
    return _write(tmp_path / "settings.json", json.dumps(settings))


def _user_settings(orchestration: dict[str, Any]) -> Path:
    """The user's own settings file, which alone may hold orchestration.curatorPipeline."""
    return _write(user_settings_path_for_write(), json.dumps({"orchestration": orchestration}))


def _series_contract_without_memory(tmp_path: Path) -> Path:
    body = "\n".join(
        [
            "---",
            "schema: ar-series-contract/v1",
            "schemaVersion: 1.0",
            "kind: series",
            "task_id: 261210-GPT",
            "task_name: tmp-task",
            "repo_name: my-repo",
            "workflow_kind: light-task",
            "memory_mode: external",
            "",
            "coordination:",
            f"  root: {(tmp_path / 'coordination').as_posix()}",
            f"  task_root: {(tmp_path / 'tasks').as_posix()}",
            f"  series_contract_path: {(tmp_path / 'contract.md').as_posix()}",
            f"  task_artifact: {(tmp_path / 'tasks' / 'task.md').as_posix()}",
            f"  worktree_group: {(tmp_path / 'worktrees').as_posix()}",
            "  leaf_id: 261210-GPT-L1",
            "",
            "code:",
            f"  repo_path: {(tmp_path / 'repo').as_posix()}",
            "  source_branch: main",
            "  work_branch: ar/tmp",
            "  base_commit: 0123456789abcdef",
            f"  worktree: {(tmp_path / 'code').as_posix()}",
            "",
            "lifecycle:",
            "  id: lifecycle-fixture",
            "",
            "memory:",
            "  mode: external",
            f"  repo_path: {(tmp_path / 'memory-repo').as_posix()}",
            f"  ledger: {(tmp_path / 'memory' / 'memory.md').as_posix()}",
            "",
            "human_review:",
            "  status: pending-review",
            "  approved_for_commit: no",
            "",
            "closeout:",
            "  status: not-started",
            "",
            "integration:",
            "  status: not-started",
            "  cleanup: pending",
            "---",
            "",
            "# Series Contract - fixture",
            "",
        ]
    )
    return _write(tmp_path / "contract.md", body)


def _run_result(*, ok: bool) -> CurationRunResult:
    return CurationRunResult(
        ok=ok,
        state="completed" if ok else "stopped",
        stop_reason="completed" if ok else "backend_error",
        run_id="curate-fixture",
        leaf_id="261210-GPT-L1",
        detail="" if ok else "fixture stop",
    )


def _invocation(tmp_path: Path, settings: Path, contract: Path) -> list[str]:
    return [
        "curate",
        "--contract",
        contract.as_posix(),
        "--out",
        (tmp_path / "out").as_posix(),
        "--config",
        settings.as_posix(),
    ]


def test_curate_is_registered_under_the_finite_dispatcher(tmp_path: Path) -> None:
    del tmp_path
    args = cli.build_parser().parse_args(["curate", "--contract", "c.md", "--out", "out"])
    assert args.func is cli._run_finite_command
    assert args.command_func is curate.run


def test_config_help_names_the_active_settings_file() -> None:
    subparsers = next(
        action
        for action in cli.build_parser()._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    action = next(
        action
        for action in subparsers.choices["curate"]._actions
        if "--config" in action.option_strings
    )
    help_text = " ".join((action.help or "").split())
    assert "active settings file" in help_text
    assert "user settings file" not in help_text


def test_run_passes_the_contract_worktrees_and_prints_the_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings, contract, code_wt, mem_wt = _leaf_world(tmp_path)
    _user_settings(
        {
            "curatorPipeline": {
                "defaultProfile": "local",
                "profiles": {
                    "local": {
                        "kind": "openai_compatible",
                        "baseUrl": "http://127.0.0.1:8080/v1",
                        "model": "qwen3",
                        "maxContext": 32_768,
                    }
                },
            }
        }
    )
    captured: dict[str, Any] = {}

    def fake_run(cfg: PipelineConfig, *, backend: Any = None) -> CurationRunResult:
        captured["cfg"] = cfg
        captured["backend"] = backend
        captured["services_bound"] = worktree_services() is not None
        captured["sigterm_installed"] = curation_lease._SIGTERM_STATE.installed
        return _run_result(ok=True)

    monkeypatch.setattr(curate, "run_curation_pipeline", fake_run)
    status = cli.main(_invocation(tmp_path, settings, contract))

    cfg = captured["cfg"]
    assert status == 0
    assert captured["services_bound"] is True
    assert captured["sigterm_installed"] is True
    assert curation_lease._SIGTERM_STATE.installed is False
    assert cfg.contract_path == contract.resolve()
    assert cfg.code_root == code_wt.resolve()
    assert cfg.memory_root == mem_wt.resolve()
    assert cfg.out_dir == (tmp_path / "out").resolve()
    assert cfg.ar.repo_id == "my-repo"
    assert isinstance(captured["backend"], OpenAICompatBackend)
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["schema"] == "ar-curation-run/v1"
    assert receipt["ok"] is True

    # SIGTERM termination during direct CLI run prints stopped receipt, exits 1, and releases lease.
    term_res = CurationRunResult(
        ok=False,
        state="stopped",
        stop_reason="terminated",
        run_id="curate-term",
        leaf_id="261210-GPT-L1",
        detail="SIGTERM deferred during commit",
    )

    def raise_term(_cfg: PipelineConfig, *, backend: Any = None) -> CurationRunResult:
        assert curation_lease._SIGTERM_STATE.installed
        raise curation_lease.TerminationRequested("SIGTERM", run_result=term_res)

    monkeypatch.setattr(curate, "run_curation_pipeline", raise_term)
    term_status = cli.main(_invocation(tmp_path, settings, contract))
    assert term_status == 1
    assert not curation_lease._SIGTERM_STATE.installed
    term_receipt = json.loads(capsys.readouterr().out)
    assert term_receipt["stopReason"] == "terminated"
    # Verify lease was released cleanly.
    reacquired = curation_lease.acquire_curation_writer_lease(tmp_path / "coordination", mem_wt)
    assert reacquired is not None
    reacquired.close()


def test_a_stopped_run_exits_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings, contract, _code_wt, _mem_wt = _leaf_world(tmp_path)
    _user_settings(
        {
            "curatorPipeline": {
                "profiles": {
                    "local": {"kind": "host_seat", "harness": "claude", "maxContext": 200_000}
                },
                "defaultProfile": "local",
            }
        }
    )
    monkeypatch.setattr(
        curate, "run_curation_pipeline", lambda cfg, *, backend=None: _run_result(ok=False)
    )
    status = cli.main(_invocation(tmp_path, settings, contract))

    assert status == 1
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["state"] == "stopped"
    assert receipt["stopReason"] == "backend_error"


def test_a_missing_contract_is_an_invocation_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path)
    missing = tmp_path / "absent-contract.md"
    status = cli.main(_invocation(tmp_path, settings, missing))
    assert status == curate.EXIT_REFUSED
    assert missing.as_posix() in capsys.readouterr().out

    # Stale/removed repository registration refuses before building a backend.
    reg_settings, reg_contract, _c, _m = _leaf_world(tmp_path / "stale")
    raw_cfg = json.loads(reg_settings.read_text(encoding="utf-8"))
    raw_cfg["repositories"] = {}
    reg_settings.write_text(json.dumps(raw_cfg), encoding="utf-8")
    backend_built: list[bool] = []
    monkeypatch.setattr(curate, "build_backend", lambda *a, **kw: backend_built.append(True))
    stale_status = cli.main(_invocation(tmp_path / "stale", reg_settings, reg_contract))
    assert stale_status == curate.EXIT_REFUSED
    assert backend_built == []
    assert "my-repo" in capsys.readouterr().out

    # Official-memory targeting refuses before building a backend.
    off_root = tmp_path / "official"
    off_settings, off_contract, _oc, _om = _leaf_world(off_root)
    official_mem = off_root / "coordination" / "memory-repos" / "ar-my-repo"
    c_text = off_contract.read_text(encoding="utf-8").replace(
        _om.as_posix(), official_mem.as_posix()
    )
    off_contract.write_text(c_text, encoding="utf-8")
    off_status = cli.main(_invocation(off_root, off_settings, off_contract))
    assert off_status == curate.EXIT_REFUSED
    assert backend_built == []
    capsys.readouterr()


def test_a_contract_without_a_memory_worktree_names_the_remedy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path)
    contract = _series_contract_without_memory(tmp_path)
    status = cli.main(_invocation(tmp_path, settings, contract))

    assert status == curate.EXIT_REFUSED
    message = capsys.readouterr().out
    assert "no memory worktree" in message
    assert "leaf enclosure contract" in message


def test_no_default_profile_is_refused_by_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings, contract, _code_wt, _mem_wt = _leaf_world(tmp_path)
    status = cli.main(_invocation(tmp_path, settings, contract))

    assert status == curate.EXIT_REFUSED
    message = capsys.readouterr().out
    assert "orchestration.curatorPipeline" in message
    assert "defaultProfile" in message


def test_an_unknown_profile_lists_the_known_profiles(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings, contract, _code_wt, _mem_wt = _leaf_world(tmp_path)
    _user_settings(
        {
            "curatorPipeline": {
                "defaultProfile": "local",
                "profiles": {
                    "local": {"kind": "host_seat", "harness": "claude", "maxContext": 200_000}
                },
            }
        }
    )
    arguments = [*_invocation(tmp_path, settings, contract), "--profile", "missing"]
    status = cli.main(arguments)

    assert status == curate.EXIT_REFUSED
    message = capsys.readouterr().out
    assert "'missing'" in message
    assert "known: local" in message


def test_an_omitted_config_uses_the_discovered_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, contract, _code_wt, _mem_wt = _leaf_world(tmp_path)
    _user_settings(
        {
            "curatorPipeline": {
                "defaultProfile": "local",
                "profiles": {
                    "local": {"kind": "host_seat", "harness": "claude", "maxContext": 200_000}
                },
            }
        }
    )
    monkeypatch.setattr(curate, "discover_config", lambda: settings)
    monkeypatch.setattr(
        curate, "run_curation_pipeline", lambda cfg, *, backend=None: _run_result(ok=True)
    )
    arguments = [
        "curate",
        "--contract",
        contract.as_posix(),
        "--out",
        (tmp_path / "out").as_posix(),
    ]
    assert cli.main(arguments) == 0


def test_a_backend_refusal_is_an_invocation_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings, contract, _code_wt, _mem_wt = _leaf_world(tmp_path)

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise CurationBackendError(
            "orchestration.curatorPipeline has no profile 'missing'; known: local"
        )

    monkeypatch.setattr(curate, "build_backend", refuse)
    status = cli.main(_invocation(tmp_path, settings, contract))

    assert status == curate.EXIT_REFUSED
    assert "no profile 'missing'" in capsys.readouterr().out


def test_a_config_refusal_closes_the_built_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, contract, _code_wt, _mem_wt = _leaf_world(tmp_path)
    closed: list[bool] = []

    class _Backend:
        def close(self) -> None:
            closed.append(True)

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("pipeline config refused")

    monkeypatch.setattr(curate, "build_backend", lambda *args, **kwargs: _Backend())
    monkeypatch.setattr(curate, "_pipeline_config", refuse)
    status = cli.main(_invocation(tmp_path, settings, contract))

    assert status == curate.EXIT_REFUSED
    assert closed == [True]


def test_the_command_carries_no_documentation_page_names() -> None:
    module_text = Path(curate.__file__).read_text(encoding="utf-8")
    assert "docs/" not in module_text
    assert "settings-json.md" not in module_text
