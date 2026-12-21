"""Branch-coverage subtest helpers for guided-curation-pipeline routing tests."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from agents_remember.application.curation_pipeline.backends.preflight import (
    _probe_host_seat_runtime,
    _probe_openai_endpoint,
)
from agents_remember.application.curation_pipeline.lease import acquire_curation_writer_lease
from agents_remember.application.curation_pipeline.orchestrator import CurationRunResult
from agents_remember.application.role_launch_context import resolve_role_launch_context
from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.pipeline.curate_execution import (
    _daemonize_and_await_release,
    execute_pipeline_receipt,
)
from agents_remember.cli.pipeline.curate_execution import main as curate_exec_main
from agents_remember.cli.pipeline.delivery_handoff import resolve_live_manager_id
from agents_remember.cli.pipeline.dispatch import (
    PipelineStartContext,
    _validate_pipeline_profile_for_start,
    start_pipeline_curator_execution,
)
from agents_remember.cli.pipeline.intake import (
    INTAKE_REVIEWER_CHECKED,
    INTAKE_STANDALONE_DASHBOARD,
    PipelineIntakeError,
    _validate_review_state_pass,
    _verify_held_pipeline_batch,
    determine_direct_start_intake,
    live_leaf_seat_receipt,
    open_held_pipeline_seat,
)
from agents_remember.cli.pipeline.memory_pass import verify_memory_pass_round
from agents_remember.cli.pipeline.options import (
    EffectiveCuratorDecision,
    _apply_curator_defaults_override,
    _paseo_down_options_fallback,
    build_curator_pipeline_agent_option,
    request_targets_pipeline,
)
from agents_remember.cli.pipeline.process_control import (
    RELEASE_BYTE,
    PipelineSpawnResult,
    _read_pipe_line,
    read_process_identity,
    spawn_pipeline_execution,
)
from agents_remember.cli.pipeline.seat_store import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    PipelineExecutionError,
    record_pipeline_inner_seat_event,
)
from agents_remember.cli.pipeline.worker_lifecycle import reconcile_pipeline_leaf_occupancy
from agents_remember.cli.role_held_messages import _DrainBatch
from agents_remember.cli.role_launch_liveness import _Replacement
from agents_remember.cli.role_launch_receipts import RECEIPT_SCHEMA, _receipt_path
from agents_remember.cli.role_message_delivery import _Refused
from agents_remember.errors import HostCallFailure
from agents_remember.kernel.agentic_settings import (
    CURATOR_PIPELINE_HARNESS,
    CuratorProfileSettings,
    load_agentic_settings,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.models.host.port import HostRuntime, RoleProfiles
from agents_remember.models.role_launcher import (
    RoleAgentOverride,
    RoleDispatchRequest,
    RoleSelection,
)
from agents_remember.tasks.document import SubTaskRef, TaskDocument
from agents_remember.tasks.route_review import ReviewFinding, ReviewRound, ReviewState
from agents_remember.tasks.store import write_task_doc
from agents_remember.worktrees.worktree_contract import (
    ContractTask,
    LeafIdentity,
    RepoBranchPlan,
    WorktreeContract,
    default_contract,
    write_contract,
)
from fastapi import HTTPException


def _init_git(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@e.invalid"],
        check=True,
        capture_output=True,
    )
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )


def _setup_temp_env(root: Path) -> tuple[McpRuntimeConfig, WorktreeContract, Path, dict[str, str]]:
    coord = root / "coord"
    code_repo = root / "demo-repo"
    mem_repo = coord / "memory-repos" / "ar-demo-repo"
    _init_git(code_repo)
    _init_git(mem_repo)
    cfg_path = root / "config.json"
    cfg_path.write_text("{}", encoding="utf-8")
    config = McpRuntimeConfig(
        config_path=cfg_path,
        coordination_root=coord,
        workspace_root=root,
        transcript_root=root / "transcripts",
        repositories={
            "demo-repo": RepositoryScope(
                repo_id="demo-repo",
                path=code_repo,
                memory_root=mem_repo,
            )
        },
    )
    task_dir = coord / "tasks" / "demo-repo" / "261210_demo"
    task_dir.mkdir(parents=True, exist_ok=True)
    write_task_doc(
        task_dir,
        TaskDocument(
            id="261210-DM",
            kind="master",
            repo="demo-repo",
            slug="master",
            title="Master",
            createdAt="2026-12-12T00:00:00Z",
            subTasks=[SubTaskRef(number="261210-DM-L1", name="Leaf", file="01_leaf.md")],
        ),
    )
    write_task_doc(
        task_dir,
        TaskDocument(
            id="261210-DM-L1",
            kind="subTask",
            repo="demo-repo",
            slug="01_leaf",
            title="Leaf",
            master="task.md",
            createdAt="2026-12-12T00:00:00Z",
        ),
    )
    contract = default_contract(
        ContractTask(
            coordination_root=coord,
            repo_name="demo-repo",
            name="261210_demo",
            workflow_kind="light-task",
            memory_mode="external",
        ),
        leaf=LeafIdentity(worktree_name="01_leaf", leaf_id="261210-DM-L1", lifecycle_id="lc-1"),
        code=RepoBranchPlan(
            repo_path=code_repo,
            source_branch="main",
            work_branch="ar/01_leaf",
            base_commit="HEAD",
        ),
        memory=RepoBranchPlan(
            repo_path=mem_repo,
            source_branch="main",
            work_branch="ar/memory-01_leaf",
            base_commit="HEAD",
        ),
    )
    _init_git(contract.code_worktree)
    assert contract.memory_worktree is not None
    _init_git(contract.memory_worktree)
    contract.contract_path.parent.mkdir(parents=True, exist_ok=True)
    write_contract(contract.contract_path, contract)
    xdg = root / "xdg"
    settings_file = xdg / "agents-remember" / "settings.json"
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text(
        json.dumps(
            {
                "orchestration": {
                    "roles": {"curator": {"harness": "curator-pipeline", "model": "LocalQwen"}},
                    "curatorPipeline": {
                        "defaultProfile": "LocalQwen",
                        "profiles": {
                            "LocalQwen": {
                                "kind": "openai_compatible",
                                "baseUrl": "http://127.0.0.1:9999/v1",
                                "model": "qwen",
                                "maxContext": 32768,
                                "maxTokens": 4096,
                                "timeoutSeconds": 10,
                            },
                            "CloudCodex": {
                                "kind": "host_seat",
                                "harness": "codex",
                                "model": "gpt-5",
                                "maxContext": 200000,
                                "maxTokens": 8192,
                                "harnessOverheadTokens": 10000,
                            },
                            "CloudClaude": {
                                "kind": "host_seat",
                                "harness": "claude",
                                "model": "claude-sonnet-4-5",
                                "maxContext": 200000,
                                "maxTokens": 8192,
                                "harnessOverheadTokens": 10000,
                            },
                        },
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    return config, contract, task_dir, {"XDG_CONFIG_HOME": xdg.as_posix()}


def run_preflight_probe_branches(case: unittest.TestCase) -> None:
    """Exercise all branches of _probe_openai_endpoint and _probe_host_seat_runtime."""
    with case.subTest("openai_endpoint_branches"):
        prof_key = CuratorProfileSettings(
            kind="openai_compatible",
            base_url="http://127.0.0.1:1/v1",
            model="m",
            api_key_env="AR_TEST_CURATOR_SECRET_KEY",
            max_context=16384,
            max_tokens=2048,
        )
        with patch.dict(os.environ, {"AR_TEST_CURATOR_SECRET_KEY": ""}):
            missing = _probe_openai_endpoint(prof_key)
            case.assertEqual(missing["reason"], "missing_api_key")
        with patch.dict(os.environ, {"AR_TEST_CURATOR_SECRET_KEY": "sk-secret-123"}):
            ok = _probe_openai_endpoint(prof_key, http_get=lambda _u, _h, _t: (200, "ok"))
            case.assertTrue(ok["ok"])
            err = _probe_openai_endpoint(
                prof_key, http_get=lambda _u, _h, _t: (500, "bad sk-secret-123")
            )
            case.assertFalse(err["ok"])
            case.assertIn("[REDACTED]", err["detail"])
            case.assertNotIn("sk-secret-123", err["detail"])

            def _boom(_u: str, _h: dict[str, str], _t: float) -> tuple[int, str]:
                raise OSError("connect failed with sk-secret-123")

            exc = _probe_openai_endpoint(prof_key, http_get=_boom)
            case.assertEqual(exc["reason"], "unreachable")
            case.assertIn("[REDACTED]", exc["detail"])

    with case.subTest("host_seat_runtime_branches"), tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, _, _, _ = _setup_temp_env(root)
        prof = CuratorProfileSettings(
            kind="host_seat", harness="claude", model="m", max_context=100000, max_tokens=4096
        )

        class _NoHost:
            def configured_host(self, _cfg: Any) -> Any:
                return None

        case.assertEqual(
            _probe_host_seat_runtime("CloudClaude", prof, config, host=cast(Any, _NoHost()))[
                "reason"
            ],
            "paseo_not_configured",
        )

        class _UnreachableHost:
            def configured_host(self, _cfg: Any) -> HostRuntime:
                return HostRuntime(home=root, listen="127.0.0.1:1")

            def read_role_profiles(self, _cfg: Any) -> RoleProfiles:
                raise HostCallFailure("down", "offline")

        case.assertEqual(
            _probe_host_seat_runtime(
                "CloudClaude", prof, config, host=cast(Any, _UnreachableHost())
            )["reason"],
            "paseo_unreachable",
        )

        class _OkHost:
            def configured_host(self, _cfg: Any) -> HostRuntime:
                return HostRuntime(home=root, listen="127.0.0.1:1")

            def read_role_profiles(self, _cfg: Any) -> RoleProfiles:
                return RoleProfiles(profiles=[], read_at=None)

        case.assertTrue(
            _probe_host_seat_runtime("CloudClaude", prof, config, host=cast(Any, _OkHost()))["ok"]
        )


def _check_pipe_and_spawn(case: unittest.TestCase) -> None:
    with case.subTest("read_pipe_line_branches"):
        r_fd, w_fd = os.pipe()
        os.write(w_fd, b"hello\n")
        os.close(w_fd)
        try:
            case.assertEqual(_read_pipe_line(r_fd, 1.0), b"hello")
        finally:
            os.close(r_fd)
        r_eof, w_eof = os.pipe()
        os.close(w_eof)
        try:
            case.assertEqual(_read_pipe_line(r_eof, 1.0), b"")
        finally:
            os.close(r_eof)
        r_to, w_to = os.pipe()
        try:
            with case.assertRaises(TimeoutError):
                _read_pipe_line(r_to, 0.01)
        finally:
            os.close(r_to)
            os.close(w_to)

    with case.subTest("spawn_pipeline_execution_branches"), tempfile.TemporaryDirectory() as tmp:
        receipt_p = Path(tmp) / "receipt.json"
        receipt_p.write_text("{}", encoding="utf-8")
        self_id = read_process_identity(os.getpid())
        assert self_id is not None

        keep_fds: list[int] = []

        def _make_fake_popen(payload: bytes) -> Any:
            class _FakePopen:
                def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
                    self._id_fd = int(cmd[cmd.index("--id-fd") + 1])
                    self._go_fd = int(cmd[cmd.index("--go-fd") + 1])
                    keep_fds.append(os.dup(self._go_fd))
                    self._done = False
                    if payload:
                        os.write(self._id_fd, payload)

                def wait(self, timeout: float | None = None) -> int:
                    _ = timeout
                    self._done = True
                    return 0

                def poll(self) -> int | None:
                    return 0 if self._done else None

                def kill(self) -> None:
                    self._done = True

            return _FakePopen

        published: list[dict[str, Any]] = []
        try:
            with patch(
                "agents_remember.cli.pipeline.process_control.subprocess.Popen",
                _make_fake_popen((json.dumps(self_id) + "\n").encode()),
            ):
                ident = spawn_pipeline_execution(receipt_p, publish_identity=published.append)
                case.assertEqual(ident["pid"], self_id["pid"])
                case.assertEqual(len(published), 1)
                case.assertEqual(os.read(keep_fds[-1], 1), RELEASE_BYTE)

            with (
                patch(
                    "agents_remember.cli.pipeline.process_control.subprocess.Popen",
                    _make_fake_popen(b""),
                ),
                case.assertRaises(PipelineExecutionError),
            ):
                spawn_pipeline_execution(receipt_p, publish_identity=lambda _d: None)

            with (
                patch(
                    "agents_remember.cli.pipeline.process_control.subprocess.Popen",
                    _make_fake_popen(b'{"pid": -1}\n'),
                ),
                case.assertRaises(PipelineExecutionError),
            ):
                spawn_pipeline_execution(receipt_p, publish_identity=lambda _d: None)
        finally:
            for fd in keep_fds:
                os.close(fd)


def _check_daemonize_and_main(case: unittest.TestCase) -> None:
    with case.subTest("inner_seat_event_branches"), tempfile.TemporaryDirectory() as tmp:
        rp = Path(tmp) / "r.json"
        rp.write_text(
            json.dumps(
                {
                    "schema": RECEIPT_SCHEMA,
                    "requestId": str(uuid.uuid4()),
                    "agentId": str(uuid.uuid4()),
                    "status": "running",
                    "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
                    "innerSeatIds": [],
                    "uncertainInnerSeatIds": [],
                }
            ),
            encoding="utf-8",
        )
        record_pipeline_inner_seat_event(rp, "minted", "s1")
        record_pipeline_inner_seat_event(rp, "created", "s1")
        record_pipeline_inner_seat_event(rp, "lost", "s2")
        record_pipeline_inner_seat_event(rp, "archived", "s1")
        record_pipeline_inner_seat_event(rp, "unknown", "s2")
        final = json.loads(rp.read_text(encoding="utf-8"))
        case.assertEqual(final["innerSeatIds"], ["s2"])
        case.assertEqual(final["uncertainInnerSeatIds"], ["s2"])

    with case.subTest("daemonize_and_main_branches"), tempfile.TemporaryDirectory() as tmp:
        # Mock os.fork / os.setsid / os._exit to exercise grandchild release and EOF abort paths.
        id_r, id_w = os.pipe()
        go_r, go_w = os.pipe()
        os.write(go_w, RELEASE_BYTE)
        os.close(go_w)
        with (
            patch("agents_remember.cli.pipeline.curate_execution.os.fork", side_effect=[0, 0]),
            patch("agents_remember.cli.pipeline.curate_execution.os.setsid"),
            patch("agents_remember.cli.pipeline.curate_execution._redirect_stdio"),
        ):
            released = _daemonize_and_await_release(id_w, go_r)
        case.assertTrue(released)
        os.close(id_r)

        id_r2, id_w2 = os.pipe()
        go_r2, go_w2 = os.pipe()
        os.close(go_w2)
        with (
            patch("agents_remember.cli.pipeline.curate_execution.os.fork", side_effect=[0, 0]),
            patch("agents_remember.cli.pipeline.curate_execution.os.setsid"),
            patch(
                "agents_remember.cli.pipeline.curate_execution.os._exit",
                side_effect=SystemExit(0),
            ),
            case.assertRaises(SystemExit),
        ):
            _daemonize_and_await_release(id_w2, go_r2)
        os.close(id_r2)

        rp = Path(tmp) / "dummy.json"
        rp.write_text("{}", encoding="utf-8")
        with (
            patch(
                "agents_remember.cli.pipeline.curate_execution.execute_pipeline_receipt",
                return_value=0,
            ) as exec_mock,
            patch(
                "agents_remember.cli.pipeline.curate_execution._daemonize_and_await_release",
                return_value=True,
            ),
        ):
            case.assertEqual(curate_exec_main(["--receipt", rp.as_posix()]), 0)
            case.assertEqual(
                curate_exec_main(
                    ["--receipt", rp.as_posix(), "--daemonize", "--id-fd", "3", "--go-fd", "4"]
                ),
                0,
            )
            case.assertEqual(exec_mock.call_count, 2)
        with case.assertRaises(ValueError):
            curate_exec_main(["--receipt", rp.as_posix(), "--daemonize"])


def run_spawn_and_daemon_branches(case: unittest.TestCase) -> None:
    """Exercise spawn_pipeline_execution, _read_pipe_line, _daemonize_and_await_release, main."""
    _check_pipe_and_spawn(case)
    _check_daemonize_and_main(case)


def run_execute_failure_branches(case: unittest.TestCase) -> None:
    """Exercise busy-lease and backend-exception paths in execute_pipeline_receipt."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, contract, task_dir, env = _setup_temp_env(root)
        assert contract.memory_worktree is not None
        req_id = uuid.uuid4()
        report_path = (
            task_dir / "notes" / "reports" / "role-launch" / f"261210-DM-L1-curator-{req_id}.md"
        )
        receipt_path = task_dir / "notes" / "reports" / "role-executions" / "curator-busy.json"
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt = {
            "schema": RECEIPT_SCHEMA,
            "requestId": str(req_id),
            "role": "curator",
            "agentId": str(uuid.uuid4()),
            "status": "running",
            "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
            "pipelineProfile": "LocalQwen",
            "intakeMode": INTAKE_STANDALONE_DASHBOARD,
            "repairRound": 1,
            "selection": {
                "role": "curator",
                "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
                "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
            },
            "pipelineLaunchSpec": {
                "profileName": "LocalQwen",
                "profileKind": "openai_compatible",
                "configPath": config.config_path.as_posix(),
                "contractPath": contract.contract_path.as_posix(),
                "worktreeGroup": contract.worktree_group.as_posix(),
                "coordinationRoot": config.coordination_root.as_posix(),
                "repoId": "demo-repo",
                "leafId": "261210-DM-L1",
                "reportPath": report_path.as_posix(),
            },
            "report": {"path": report_path.as_posix(), "canonicalPath": report_path.as_posix()},
        }
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

        with case.subTest("busy_lease_path"):
            held = acquire_curation_writer_lease(config.coordination_root, contract.memory_worktree)
            assert held is not None
            try:
                with (
                    patch.dict(os.environ, env),
                    patch(
                        "agents_remember.cli.pipeline.curate_execution.load_config",
                        return_value=config,
                    ),
                ):
                    code = execute_pipeline_receipt(receipt_path)
                case.assertEqual(code, 1)
                data = json.loads(receipt_path.read_text(encoding="utf-8"))
                case.assertEqual(data["stopReason"], "memory_writer_busy")
            finally:
                held.close()

        with case.subTest("backend_exception_path"):
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            with (
                patch.dict(os.environ, env),
                patch(
                    "agents_remember.cli.pipeline.curate_execution.load_config",
                    return_value=config,
                ),
                patch(
                    "agents_remember.cli.pipeline.curate_execution.run_curation_pipeline",
                    side_effect=RuntimeError("boom"),
                ),
            ):
                code = execute_pipeline_receipt(receipt_path)
            case.assertEqual(code, 1)
            data = json.loads(receipt_path.read_text(encoding="utf-8"))
            case.assertEqual(data["stopReason"], "backend_error")

        with case.subTest("non_ok_curation_result"):
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            failed_res = CurationRunResult(
                ok=False,
                state="failed",
                stop_reason="stage1_failed",
                detail="bad json",
                run_id="r2",
                leaf_id="261210-DM-L1",
                out_dir=root.as_posix(),
                computation_ok=False,
                evidence_flushed=True,
                inner_seats_archived=True,
            )
            with (
                patch.dict(os.environ, env),
                patch(
                    "agents_remember.cli.pipeline.curate_execution.load_config",
                    return_value=config,
                ),
                patch(
                    "agents_remember.cli.pipeline.curate_execution.run_curation_pipeline",
                    return_value=failed_res,
                ),
            ):
                code = execute_pipeline_receipt(receipt_path)
            case.assertEqual(code, 1)


def run_dispatch_and_intake_branches(case: unittest.TestCase) -> None:  # noqa: PLR0915
    """Exercise dispatch, occupancy, defaults override, and held/direct intake branches."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, contract, task_dir, env = _setup_temp_env(root)
        sel_dict = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        req_start = RoleDispatchRequest.model_validate(
            {
                **sel_dict,
                "requestId": str(uuid.uuid4()),
                "action": "start",
                "agentOverride": {"agentId": "curator-pipeline", "modelId": "LocalQwen"},
            }
        )
        context = resolve_role_launch_context(config, req_start)

        with patch.dict(os.environ, env):
            settings = load_agentic_settings(config.coordination_root)

            with case.subTest("apply_curator_defaults_override_branches"):
                rd_pass: dict[str, Any] = {}
                _apply_curator_defaults_override(
                    config,
                    settings,
                    EffectiveCuratorDecision(
                        selected_defaults={"agent": "claude", "model": "x"},
                        effective_agent="claude",
                        targets_pipeline=False,
                    ),
                    rd_pass,
                    "/u.json",
                )
                case.assertEqual(rd_pass["settingsPath"], "/u.json")
                rd_ok: dict[str, Any] = {"refusal": "old"}
                _apply_curator_defaults_override(
                    config,
                    settings,
                    EffectiveCuratorDecision(
                        selected_defaults={"agent": CURATOR_PIPELINE_HARNESS, "model": "LocalQwen"},
                        effective_agent=CURATOR_PIPELINE_HARNESS,
                        targets_pipeline=True,
                    ),
                    rd_ok,
                    "/u.json",
                )
                case.assertTrue(rd_ok["available"])
                case.assertNotIn("refusal", rd_ok)
                rd_missing: dict[str, Any] = {}
                _apply_curator_defaults_override(
                    config,
                    settings,
                    EffectiveCuratorDecision(
                        selected_defaults={"agent": CURATOR_PIPELINE_HARNESS, "model": "NoSuch"},
                        effective_agent=CURATOR_PIPELINE_HARNESS,
                        targets_pipeline=True,
                    ),
                    rd_missing,
                    "/u.json",
                )
                case.assertFalse(rd_missing["available"])
                rd_codex: dict[str, Any] = {}
                _apply_curator_defaults_override(
                    config,
                    settings,
                    EffectiveCuratorDecision(
                        selected_defaults={
                            "agent": CURATOR_PIPELINE_HARNESS,
                            "model": "CloudCodex",
                        },
                        effective_agent=CURATOR_PIPELINE_HARNESS,
                        targets_pipeline=True,
                    ),
                    rd_codex,
                    "/u.json",
                )
                case.assertFalse(rd_codex["available"])
                pipe_opt = build_curator_pipeline_agent_option(settings, paseo_available=False)
                outage = _paseo_down_options_fallback(
                    settings,
                    EffectiveCuratorDecision(
                        selected_defaults={"agent": "claude", "model": "claude-sonnet-4-5"},
                        effective_agent="claude",
                        targets_pipeline=False,
                    ),
                    pipe_opt,
                    "/u.json",
                    "down",
                )
                assert outage is not None
                case.assertEqual(outage["roleDefaults"]["agent"], "claude")
                case.assertFalse(outage["roleDefaults"]["available"])

            with case.subTest("validate_pipeline_profile_for_start_branches"):
                pname, _ = _validate_pipeline_profile_for_start(
                    config, settings, context, req_start
                )
                case.assertEqual(pname, "LocalQwen")
                req_codex = req_start.model_copy(
                    update={
                        "agent_override": RoleAgentOverride(
                            agentId="curator-pipeline", modelId="CloudCodex"
                        )
                    }
                )
                with case.assertRaises(HTTPException):
                    _validate_pipeline_profile_for_start(config, settings, context, req_codex)
                req_missing = req_start.model_copy(
                    update={
                        "agent_override": RoleAgentOverride(
                            agentId="curator-pipeline", modelId="MissingProfile"
                        )
                    }
                )
                with case.assertRaises(HTTPException):
                    _validate_pipeline_profile_for_start(config, settings, context, req_missing)

            with case.subTest("start_pipeline_curator_execution_held_and_direct"):
                held_path = task_dir / "notes" / "reports" / "role-executions" / "curator-held.json"
                with patch(
                    "agents_remember.cli.pipeline.dispatch._resolve_workspace",
                    return_value={
                        "path": contract.worktree_group.as_posix(),
                        "contractPath": contract.contract_path.as_posix(),
                        "codeRoot": contract.code_worktree.as_posix(),
                        "memoryRoot": contract.memory_worktree.as_posix()
                        if contract.memory_worktree
                        else "",
                    },
                ):
                    held_resp = start_pipeline_curator_execution(
                        config,
                        context,
                        req_start,
                        PipelineStartContext(None, True, held_path, "d1"),
                    )
                    assert held_resp is not None
                    case.assertEqual(json.loads(bytes(held_resp.body))["status"], "held")

                    direct_path = (
                        task_dir / "notes" / "reports" / "role-executions" / "curator-direct.json"
                    )
                    live_proc_id = read_process_identity(os.getpid())
                    assert live_proc_id is not None

                    def _stub_spawn(
                        _p: Path, *, publish_identity: Any, **_kw: Any
                    ) -> dict[str, Any]:
                        publish_identity(live_proc_id)
                        return live_proc_id

                    with patch(
                        "agents_remember.cli.pipeline.process_control.spawn_pipeline_execution",
                        side_effect=_stub_spawn,
                    ):
                        dir_resp = start_pipeline_curator_execution(
                            config,
                            context,
                            req_start,
                            PipelineStartContext(None, False, direct_path, "d2"),
                        )
                    assert dir_resp is not None
                    body = json.loads(bytes(dir_resp.body))
                    case.assertEqual(body["status"], "running")
                    case.assertEqual(body["intakeMode"], INTAKE_STANDALONE_DASHBOARD)

            with case.subTest("replacement_and_occupancy_branches"):
                self_id = read_process_identity(os.getpid())
                assert self_id is not None
                live_occ_path = (
                    task_dir / "notes" / "reports" / "role-executions" / "curator-live-occ.json"
                )
                live_occ_rec: dict[str, Any] = {
                    "schema": RECEIPT_SCHEMA,
                    "requestId": str(uuid.uuid4()),
                    "role": "curator",
                    "agentId": "a1",
                    "status": "running",
                    "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
                    "pipelineProcess": self_id,
                    "innerSeatIds": [],
                }
                live_occ_path.write_text(json.dumps(live_occ_rec), encoding="utf-8")
                with case.assertRaises(HTTPException):
                    reconcile_pipeline_leaf_occupancy(
                        config, live_occ_path, live_occ_rec, _Replacement(None, "a1", False, "r1")
                    )
                case.assertNotIn("retireIntent", json.loads(live_occ_path.read_text("utf-8")))
                with (
                    patch(
                        "agents_remember.cli.pipeline.worker_lifecycle.stop_pipeline_process",
                        return_value="unknown",
                    ),
                    case.assertRaises(HTTPException),
                ):
                    reconcile_pipeline_leaf_occupancy(
                        config, live_occ_path, live_occ_rec, _Replacement(None, "a1", True, "r1")
                    )
                case.assertNotIn("retireIntent", json.loads(live_occ_path.read_text("utf-8")))
                with (
                    patch(
                        "agents_remember.cli.pipeline.worker_lifecycle.pipeline_process_liveness",
                        return_value="unknown",
                    ),
                    case.assertRaises(HTTPException),
                ):
                    reconcile_pipeline_leaf_occupancy(
                        config, live_occ_path, live_occ_rec, _Replacement(None, "a1", True, "r1")
                    )
                case.assertNotIn("retireIntent", json.loads(live_occ_path.read_text("utf-8")))

                occ_path = task_dir / "notes" / "reports" / "role-executions" / "curator-occ.json"
                occ_rec: dict[str, Any] = {
                    "schema": RECEIPT_SCHEMA,
                    "requestId": str(uuid.uuid4()),
                    "role": "curator",
                    "agentId": "holder-1",
                    "status": "completed",
                    "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
                    "innerSeatIds": [],
                }
                occ_path.write_text(json.dumps(occ_rec), encoding="utf-8")
                with case.assertRaises(HTTPException):
                    reconcile_pipeline_leaf_occupancy(
                        config, occ_path, occ_rec, _Replacement(None, None, False, "r1")
                    )
                with case.assertRaises(HTTPException):
                    reconcile_pipeline_leaf_occupancy(
                        config, occ_path, occ_rec, _Replacement(None, "other", False, "r1")
                    )
                # Retired receipt archives cleanly.
                ret_rec = {
                    **occ_rec,
                    "retiredBy": {"role": "manager", "at": "2026-12-12T00:00:00Z"},
                }
                occ_path.write_text(json.dumps(ret_rec), encoding="utf-8")
                reconcile_pipeline_leaf_occupancy(
                    config, occ_path, ret_rec, _Replacement(None, None, False, "r1")
                )
                # Full replacement with owed inner seat refused, then succeeded when settled.
                occ_path.write_text(json.dumps(occ_rec), encoding="utf-8")
                with (
                    patch(
                        "agents_remember.cli.pipeline.worker_lifecycle.settle_pipeline_inner_seats",
                        return_value=SimpleNamespace(
                            owed=({"agentId": "inner-1", "reason": "host down"},)
                        ),
                    ),
                    case.assertRaises(HTTPException),
                ):
                    reconcile_pipeline_leaf_occupancy(
                        config, occ_path, occ_rec, _Replacement(None, "holder-1", False, "r1")
                    )
                occ_rec2 = {**occ_rec, "requestId": str(uuid.uuid4())}
                occ_path.write_text(json.dumps(occ_rec2), encoding="utf-8")
                with patch(
                    "agents_remember.cli.pipeline.worker_lifecycle.settle_pipeline_inner_seats",
                    return_value=SimpleNamespace(owed=()),
                ):
                    reconcile_pipeline_leaf_occupancy(
                        config, occ_path, occ_rec2, _Replacement(None, "holder-1", False, "r1")
                    )
                # Exercise request_targets_pipeline branches directly.
                case.assertTrue(request_targets_pipeline(config, req_start))
                req_no_ovr = req_start.model_copy(update={"agent_override": None})
                case.assertTrue(request_targets_pipeline(config, req_no_ovr))
                req_rev = req_start.model_copy(update={"action": "revive"})
                case.assertFalse(request_targets_pipeline(config, req_rev))

            with case.subTest("intake_helpers_and_negative_branches"):
                # Seed manager + reviewer receipts at their canonical _receipt_path locations.
                exec_dir = task_dir / "notes" / "reports" / "role-executions"
                exec_dir.mkdir(parents=True, exist_ok=True)
                mgr_id = str(uuid.uuid4())
                rev_id = str(uuid.uuid4())
                mgr_sel = {
                    "role": "manager",
                    "masterDocumentRef": sel_dict["masterDocumentRef"],
                }
                rev_sel = {
                    "role": "reviewer",
                    "masterDocumentRef": sel_dict["masterDocumentRef"],
                    "taskDocumentRef": sel_dict["taskDocumentRef"],
                }
                mgr_p = _receipt_path(config, RoleSelection.model_validate(mgr_sel))
                mgr_p.parent.mkdir(parents=True, exist_ok=True)
                mgr_p.write_text(
                    json.dumps(
                        {
                            "schema": RECEIPT_SCHEMA,
                            "role": "manager",
                            "agentId": mgr_id,
                            "status": "running",
                            "selection": mgr_sel,
                        }
                    ),
                    encoding="utf-8",
                )
                rev_p = _receipt_path(config, RoleSelection.model_validate(rev_sel))
                rev_p.parent.mkdir(parents=True, exist_ok=True)
                rev_p.write_text(
                    json.dumps(
                        {
                            "schema": RECEIPT_SCHEMA,
                            "role": "reviewer",
                            "agentId": rev_id,
                            "status": "running",
                            "selection": rev_sel,
                        }
                    ),
                    encoding="utf-8",
                )
                found_rev = live_leaf_seat_receipt(config, sel_dict, "reviewer")
                case.assertIsNotNone(found_rev)
                found_mgr = resolve_live_manager_id(
                    config, {"selection": sel_dict, "parentAgentId": None}
                )
                case.assertEqual(found_mgr, mgr_id)
                # Direct start on managed leaf (Reviewer exists) before code PASS -> 409!
                with case.assertRaises(HTTPException):
                    determine_direct_start_intake(config, context, contract, started_by=None)
                # Direct start with mocked verified PASS -> reviewer-checked!
                with patch(
                    "agents_remember.cli.pipeline.intake.verify_code_pass_evidence",
                    return_value=SimpleNamespace(to_dict=lambda: {"mode": INTAKE_REVIEWER_CHECKED}),
                ):
                    mode, _ = determine_direct_start_intake(
                        config, context, contract, started_by=None
                    )
                    case.assertEqual(mode, INTAKE_REVIEWER_CHECKED)

                # _validate_review_state_pass negative & same-round correction branches
                corrected_state = ReviewState(
                    round=1,
                    pending=False,
                    candidateIdentity="candidate-v1:" + "a" * 64,
                    recordedRounds=[
                        ReviewRound(
                            round=1,
                            kind="code",
                            verdict="pass",
                            findingsRemain=True,
                            producerChecksConfirmed=True,
                            verdictRef="v.md",
                        )
                    ],
                    remainingFindingIds=[],
                )
                case.assertEqual(
                    _validate_review_state_pass(corrected_state),
                    (1, "v.md", "candidate-v1:" + "a" * 64),
                )
                for bad_state in (
                    None,
                    ReviewState(
                        round=1,
                        pending=True,
                        recordedRounds=[
                            ReviewRound(
                                round=1,
                                kind="code",
                                verdict="pass",
                                findingsRemain=False,
                                producerChecksConfirmed=True,
                                verdictRef="v.md",
                            )
                        ],
                        remainingFindingIds=[],
                    ),
                    ReviewState(
                        round=1,
                        pending=False,
                        baselineFindings=[ReviewFinding(findingId="F1", description="open")],
                        recordedRounds=[
                            ReviewRound(
                                round=1,
                                kind="code",
                                verdict="pass",
                                findingsRemain=False,
                                producerChecksConfirmed=True,
                                verdictRef="v.md",
                            )
                        ],
                        remainingFindingIds=["F1"],
                    ),
                    ReviewState(
                        round=1,
                        pending=False,
                        recordedRounds=[
                            ReviewRound(
                                round=1,
                                kind="code",
                                verdict=None,
                                findingsRemain=False,
                                producerChecksConfirmed=True,
                                verdictRef="v.md",
                            )
                        ],
                        remainingFindingIds=[],
                    ),
                    ReviewState(
                        round=1,
                        pending=False,
                        recordedRounds=[
                            ReviewRound(
                                round=1,
                                kind="code",
                                verdict="block",
                                findingsRemain=False,
                                producerChecksConfirmed=True,
                                verdictRef="v.md",
                            )
                        ],
                        remainingFindingIds=[],
                    ),
                    ReviewState(
                        round=1,
                        pending=False,
                        recordedRounds=[
                            ReviewRound(
                                round=1,
                                kind="code",
                                verdict="pass",
                                findingsRemain=False,
                                producerChecksConfirmed=False,
                                verdictRef="v.md",
                            )
                        ],
                        remainingFindingIds=[],
                    ),
                    ReviewState(
                        round=1,
                        pending=False,
                        recordedRounds=[
                            ReviewRound(
                                round=1,
                                kind="code",
                                verdict="pass",
                                findingsRemain=False,
                                producerChecksConfirmed=True,
                                verdictRef="",
                            )
                        ],
                        remainingFindingIds=[],
                    ),
                    ReviewState(
                        round=1,
                        pending=False,
                        candidateIdentity="",
                        recordedRounds=[
                            ReviewRound(
                                round=1,
                                kind="code",
                                verdict="pass",
                                findingsRemain=False,
                                producerChecksConfirmed=True,
                                verdictRef="v.md",
                            )
                        ],
                        remainingFindingIds=[],
                    ),
                ):
                    with case.assertRaises(PipelineIntakeError):
                        _validate_review_state_pass(bad_state)

                # _verify_held_pipeline_batch & open_held_pipeline_seat error branches
                bad_batch = _DrainBatch(
                    config,
                    exec_dir / "x.json",
                    {},
                    contract.worktree_group.as_posix(),
                    "c0",
                    [],
                    "c",
                )
                ev, err = _verify_held_pipeline_batch(bad_batch, [])
                case.assertIsNone(ev)
                case.assertEqual(err["outcome"], "cannot-open")  # type: ignore[index]
                bad_batch2 = _DrainBatch(
                    config,
                    exec_dir / "x.json",
                    {"pipelineLaunchSpec": {"contractPath": contract.contract_path.as_posix()}},
                    contract.worktree_group.as_posix(),
                    "c0",
                    [],
                    "c",
                )
                ev2, err2 = _verify_held_pipeline_batch(bad_batch2, [])
                case.assertIsNone(ev2)
                case.assertEqual(err2["outcome"], "cannot-open")  # type: ignore[index]

                # open_held_pipeline_seat happy & refusal branches
                open_p = exec_dir / "curator-open.json"
                open_rec = {
                    "schema": RECEIPT_SCHEMA,
                    "requestId": str(uuid.uuid4()),
                    "role": "curator",
                    "agentId": "c-held-1",
                    "status": "held",
                    "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
                    "pipelineProfile": "LocalQwen",
                    "selection": sel_dict,
                    "workspace": {"path": contract.worktree_group.as_posix()},
                    "pipelineLaunchSpec": {"contractPath": contract.contract_path.as_posix()},
                }
                open_p.write_text(json.dumps(open_rec), encoding="utf-8")

                class _FakeTx:
                    def __init__(self, rec: dict[str, Any]) -> None:
                        self.receipt = rec

                    def __enter__(self) -> _FakeTx:
                        return self

                    def __exit__(self, *_a: Any) -> None:
                        return None

                open_batch = _DrainBatch(
                    config,
                    open_p,
                    open_rec,
                    contract.worktree_group.as_posix(),
                    "c-held-1",
                    [{"id": "m1"}],
                    "claim-1",
                )
                with (
                    patch(
                        "agents_remember.cli.role_held_messages._confirmed",
                        return_value=[{"id": "m1"}],
                    ),
                    patch("agents_remember.cli.role_held_messages._stage_batch_ends"),
                    patch(
                        "agents_remember.cli.role_held_store.open_held_store",
                        side_effect=lambda _r: _FakeTx(open_rec),
                    ),
                    patch("agents_remember.cli.role_held_store._release_claim"),
                    patch("agents_remember.cli.role_held_store._remove_ids", return_value=["m1"]),
                    patch(
                        "agents_remember.cli.pipeline.intake._verify_held_pipeline_batch",
                        return_value=(None, {"outcome": "cannot-open", "detail": "refused"}),
                    ),
                ):
                    case.assertEqual(open_held_pipeline_seat(open_batch)["outcome"], "cannot-open")
                with (
                    patch(
                        "agents_remember.cli.role_held_messages._confirmed",
                        return_value=[{"id": "m1"}],
                    ),
                    patch("agents_remember.cli.role_held_messages._stage_batch_ends"),
                    patch(
                        "agents_remember.cli.role_held_store.open_held_store",
                        side_effect=lambda _r: _FakeTx(open_rec),
                    ),
                    patch("agents_remember.cli.role_held_store._remove_ids", return_value=["m1"]),
                    patch(
                        "agents_remember.cli.pipeline.intake._verify_held_pipeline_batch",
                        return_value=(
                            SimpleNamespace(
                                round_number=1,
                                reviewer_agent_id=rev_id,
                                to_dict=lambda: {"ok": True},
                            ),
                            None,
                        ),
                    ),
                    patch(
                        "agents_remember.cli.pipeline.intake.spawn_pipeline_worker",
                        return_value=PipelineSpawnResult(
                            ok=True,
                            process_identity={"pid": 1},
                            receipt={
                                **open_rec,
                                "status": "running",
                                "execution": {
                                    "kind": GUIDED_PIPELINE_EXECUTION_KIND,
                                    "agentId": "c-held-1",
                                },
                            },
                        ),
                    ),
                ):
                    opened = open_held_pipeline_seat(open_batch)
                    case.assertEqual(opened["outcome"], "opened")
                    case.assertNotIn("skipWaitForTurn", opened)

                # verify_memory_pass_round negative branches
                for bad_rec in (
                    {"status": "running", "agentId": "c1"},
                    {"status": "completed", "agentId": "c1", "selection": {}},
                    {"status": "completed", "agentId": "c1", "selection": sel_dict},
                ):
                    with case.assertRaises(_Refused):
                        verify_memory_pass_round(
                            config, StartingAgent("other", "reviewer", "261210-DM-L1"), bad_rec
                        )
                with case.assertRaises(_Refused):
                    verify_memory_pass_round(
                        config,
                        StartingAgent(rev_id, "reviewer", "261210-DM-L1"),
                        {"status": "completed", "agentId": "c1", "selection": sel_dict},
                    )
