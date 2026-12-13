"""CLI proofs for ``agents-remember curate``: registration, wiring, refusals and exit codes.

Every case runs in the worktree's own interpreter against temporary settings and contracts.
No model backend is called: the pipeline entry point is replaced where the test needs its
arguments, and every refusal happens before a backend exists.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import pytest

MCP_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(MCP_SRC))

from _user_settings_guard import user_settings_path_for_write
from agents_remember.application.curation_pipeline.backends.openai_compat import (
    OpenAICompatBackend,
)
from agents_remember.application.curation_pipeline.config import PipelineConfig
from agents_remember.application.curation_pipeline.orchestrator import CurationRunResult
from agents_remember.cli import __main__ as cli
from agents_remember.cli import curate
from agents_remember.errors import CurationBackendError
from agents_remember.kernel.worktree_service_binding import worktree_services


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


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


def _contract(
    tmp_path: Path,
    *,
    kind: str = "leaf",
    include_memory_worktree: bool = True,
) -> Path:
    memory = (tmp_path / "memory").as_posix()
    memory_lines = [
        "memory:",
        "  mode: external",
        f"  repo_path: {(tmp_path / 'memory-repo').as_posix()}",
        f"  ledger: {(tmp_path / 'memory' / 'memory.md').as_posix()}",
    ]
    if include_memory_worktree:
        memory_lines.insert(2, f"  worktree: {memory}")
    body = "\n".join(
        [
            "---",
            "schema: ar-series-contract/v1",
            "schemaVersion: 1.0",
            f"kind: {kind}",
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
            *memory_lines,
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
    settings = _settings(tmp_path)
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
    contract = _contract(tmp_path)
    captured: dict[str, Any] = {}

    def fake_run(cfg: PipelineConfig, *, backend: Any = None) -> CurationRunResult:
        captured["cfg"] = cfg
        captured["backend"] = backend
        captured["services_bound"] = worktree_services() is not None
        return _run_result(ok=True)

    monkeypatch.setattr(curate, "run_curation_pipeline", fake_run)
    status = cli.main(_invocation(tmp_path, settings, contract))

    cfg = captured["cfg"]
    assert status == 0
    assert captured["services_bound"] is True
    assert cfg.contract_path == contract.resolve()
    assert cfg.code_root == (tmp_path / "code").resolve()
    assert cfg.memory_root == (tmp_path / "memory").resolve()
    assert cfg.out_dir == (tmp_path / "out").resolve()
    assert cfg.ar.repo_id == "my-repo"
    assert isinstance(captured["backend"], OpenAICompatBackend)
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["schema"] == "ar-curation-run/v1"
    assert receipt["ok"] is True


def test_a_stopped_run_exits_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path)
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
    contract = _contract(tmp_path)
    monkeypatch.setattr(
        curate, "run_curation_pipeline", lambda cfg, *, backend=None: _run_result(ok=False)
    )
    status = cli.main(_invocation(tmp_path, settings, contract))

    assert status == 1
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["state"] == "stopped"
    assert receipt["stopReason"] == "backend_error"


def test_a_missing_contract_is_an_invocation_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path)
    missing = tmp_path / "absent-contract.md"
    status = cli.main(_invocation(tmp_path, settings, missing))

    assert status == curate.EXIT_REFUSED
    assert missing.as_posix() in capsys.readouterr().out


def test_a_contract_without_a_memory_worktree_names_the_remedy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path)
    contract = _contract(tmp_path, kind="series", include_memory_worktree=False)
    status = cli.main(_invocation(tmp_path, settings, contract))

    assert status == curate.EXIT_REFUSED
    message = capsys.readouterr().out
    assert "no memory worktree" in message
    assert "leaf enclosure contract" in message


def test_no_default_profile_is_refused_by_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path)
    contract = _contract(tmp_path)
    status = cli.main(_invocation(tmp_path, settings, contract))

    assert status == curate.EXIT_REFUSED
    message = capsys.readouterr().out
    assert "orchestration.curatorPipeline" in message
    assert "defaultProfile" in message


def test_an_unknown_profile_lists_the_known_profiles(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path)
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
    contract = _contract(tmp_path)
    arguments = [*_invocation(tmp_path, settings, contract), "--profile", "missing"]
    status = cli.main(arguments)

    assert status == curate.EXIT_REFUSED
    message = capsys.readouterr().out
    assert "'missing'" in message
    assert "known: local" in message


def test_an_omitted_config_uses_the_discovered_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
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
    contract = _contract(tmp_path)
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
    settings = _settings(tmp_path)
    contract = _contract(tmp_path)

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
    settings = _settings(tmp_path)
    contract = _contract(tmp_path)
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
