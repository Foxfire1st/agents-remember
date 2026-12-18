"""Identity, observed-choice, and registry-lifecycle subtests for detached curator pipeline."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from agents_remember.application.agent_binding import (
    CLEARED_SEAT_VARIABLES,
    AgentBinding,
    read_agent_binding,
)
from agents_remember.application.curation_pipeline.orchestrator import CurationRunResult
from agents_remember.application.role_launch_context import resolve_role_launch_context
from agents_remember.canvas.explainer_binding import EXPLAINER_BINDING_ENV
from agents_remember.cli.curate_execution import (
    _verify_profile_identity,
    execute_pipeline_receipt,
)
from agents_remember.cli.paseo_launch import build_launch_call
from agents_remember.cli.paseo_role_recipients import is_minted_agent_id
from agents_remember.cli.role_activity import publish_receipt_role_agent
from agents_remember.cli.role_launch_receipts import (
    RECEIPT_SCHEMA,
    _receipt_path,
    _write_receipt,
)
from agents_remember.cli.role_pipeline_dispatch import (
    PipelineStartContext,
    reconcile_pipeline_leaf_occupancy,
    start_pipeline_curator_execution,
)
from agents_remember.cli.role_pipeline_intake import (
    INTAKE_STANDALONE_DASHBOARD,
    _spawn_opened_pipeline,
)
from agents_remember.cli.role_pipeline_seat import (
    CURATOR_PIPELINE_HARNESS,
    GUIDED_PIPELINE_EXECUTION_KIND,
    RELEASE_BYTE,
    apply_observed_pipeline_choices,
    pipeline_profile_observed_effort,
    pipeline_receipt_agent_binding,
    pipeline_receipt_environment,
    read_process_identity,
    spawn_pipeline_execution,
)
from agents_remember.cli.role_retire import _retire_pipeline_seat
from agents_remember.kernel._agentic_settings_core import CuratorProfileSettings
from agents_remember.models.host.port import SeatChoices, SeatLaunch, WorkspacePlacement
from agents_remember.models.role_launcher import RoleDispatchRequest, RoleSelection
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.serving.paseo.paseo_plugin_files import read_role_agents
from agents_remember.serving.paseo.paseo_settings import PaseoRuntimeSettings
from curator_pipeline_routing_support import _setup_temp_env
from fastapi import HTTPException
from paseo_runtime_test_support import write_runtime_block


def _workspace_stub(contract: Any) -> dict[str, str]:
    assert contract.memory_worktree is not None
    return {
        "contractPath": contract.contract_path.as_posix(),
        "codeRoot": contract.code_worktree.as_posix(),
        "memoryRoot": contract.memory_worktree.as_posix(),
    }


def _make_running_receipt(
    config: Any, contract: Any, task_dir: Path, sel: dict[str, Any]
) -> tuple[Path, dict[str, Any]]:
    cur_req_id, cur_agent_id = str(uuid.uuid4()), str(uuid.uuid4())
    report_p = (
        task_dir / "notes" / "reports" / "role-launch" / f"261210-DM-L1-curator-{cur_req_id}.md"
    )
    rec_p = _receipt_path(config, RoleSelection.model_validate(sel))
    rec_p.parent.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema": RECEIPT_SCHEMA,
        "requestId": cur_req_id,
        "role": "curator",
        "agentId": cur_agent_id,
        "status": "running",
        "heldStoreGeneration": 0,
        "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
        "pipelineProfile": "LocalQwen",
        "intakeMode": INTAKE_STANDALONE_DASHBOARD,
        "repairRound": 1,
        "selection": sel,
        "report": {"path": report_p.as_posix(), "canonicalPath": report_p.as_posix()},
        "pipelineLaunchSpec": {
            "profileName": "LocalQwen",
            "profileKind": "openai_compatible",
            "profileTarget": "http://127.0.0.1:9999/v1",
            "profileModel": "qwen",
            "configPath": config.config_path.as_posix(),
            "contractPath": contract.contract_path.as_posix(),
            "worktreeGroup": contract.worktree_group.as_posix(),
            "coordinationRoot": config.coordination_root.as_posix(),
            "repoId": "demo-repo",
            "leafId": "261210-DM-L1",
            "reportPath": report_p.as_posix(),
        },
    }
    rec_p.write_text(json.dumps(receipt), encoding="utf-8")
    return rec_p, receipt


def _check_4a_spawn_and_runner_isolation(case: unittest.TestCase) -> None:
    with case.subTest("4A_spawn_and_runner_env_isolation"), tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, contract, task_dir, env = _setup_temp_env(root)
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        rec_p, receipt = _make_running_receipt(config, contract, task_dir, sel)
        cur_agent_id = receipt["agentId"]
        case.assertTrue(is_minted_agent_id(cur_agent_id))
        rev_binding = AgentBinding(
            agent_id=str(uuid.uuid4()),
            role="reviewer",
            request_id=str(uuid.uuid4()),
            report_path="/tmp/reviewer-report.md",
            master_ref=TaskDocumentRef(repository="demo-repo", path="261210_demo/task.json"),
            task_ref=TaskDocumentRef(repository="demo-repo", path="261210_demo/01_leaf.json"),
        )
        dirty_env = {
            **env,
            **rev_binding.environment(),
            "AR_SPAWN_ROLE": "reviewer",
            "AR_HOSTED_SESSION_ID": "stale-sess",
            EXPLAINER_BINDING_ENV: "explainer-leak",
        }
        self_id = read_process_identity(os.getpid())
        assert self_id is not None
        captured_envs: list[dict[str, str]] = []
        go_dups: list[int] = []

        class _CapturingPopen:
            def __init__(self, cmd: list[str], **kwargs: Any) -> None:
                captured_envs.append(dict(kwargs["env"]))
                go_dups.append(os.dup(int(cmd[cmd.index("--go-fd") + 1])))
                os.write(int(cmd[cmd.index("--id-fd") + 1]), (json.dumps(self_id) + "\n").encode())
                self._done = False

            def wait(self, timeout: float | None = None) -> int:
                _ = timeout
                self._done = True
                return 0

            def poll(self) -> int | None:
                return 0 if self._done else None

            def kill(self) -> None:
                self._done = True

        try:
            with (
                patch.dict(os.environ, dirty_env, clear=False),
                patch("agents_remember.cli.role_pipeline_seat.subprocess.Popen", _CapturingPopen),
            ):
                spawn_pipeline_execution(rec_p, publish_identity=lambda _ident: None)
                case.assertEqual(os.environ["AR_ROLE"], "reviewer")
                case.assertEqual(os.environ[EXPLAINER_BINDING_ENV], "explainer-leak")
            case.assertEqual(os.read(go_dups[0], 1), RELEASE_BYTE)
        finally:
            for fd in go_dups:
                os.close(fd)
        child_env = captured_envs[0]
        case.assertNotIn(EXPLAINER_BINDING_ENV, child_env)
        for cleared in CLEARED_SEAT_VARIABLES:
            case.assertEqual(child_env[cleared], "")
        parsed_child = read_agent_binding(child_env)
        assert parsed_child is not None
        case.assertEqual(parsed_child, pipeline_receipt_agent_binding(receipt))
        case.assertNotIn(
            EXPLAINER_BINDING_ENV, pipeline_receipt_environment(receipt, base_env=dirty_env)
        )
        _assert_runner_save_restore_and_auth(
            case,
            SimpleNamespace(
                config=config,
                rec_p=rec_p,
                receipt=receipt,
                dirty_env=dirty_env,
                rev_binding=rev_binding,
                parsed_child=parsed_child,
                cur_agent_id=cur_agent_id,
                root=root,
            ),
        )


def _assert_runner_save_restore_and_auth(case: unittest.TestCase, ctx: Any) -> None:
    seen_in_run: list[tuple[AgentBinding | None, bool, str]] = []

    def _spy_run(*_a: Any, **_kw: Any) -> CurationRunResult:
        inner_call = build_launch_call(
            SeatLaunch(
                agent_id=str(uuid.uuid4()),
                request_id=str(uuid.uuid4()),
                role="curator",
                provider="claude",
                title="inner",
                labels={},
                recovery_note="note",
                prompt=None,
                tool_server=None,
                placement=WorkspacePlacement(folder=ctx.root.as_posix()),
                choices=SeatChoices(model="claude-sonnet-4-6"),
            )
        )
        seen_in_run.append(
            (read_agent_binding(), EXPLAINER_BINDING_ENV in os.environ, json.dumps(inner_call))
        )
        raise RuntimeError("verify restore on exception")

    with (
        patch.dict(os.environ, ctx.dirty_env, clear=False),
        patch("agents_remember.cli.curate_execution.load_config", return_value=ctx.config),
        patch("agents_remember.cli.curate_execution.run_curation_pipeline", side_effect=_spy_run),
    ):
        case.assertEqual(execute_pipeline_receipt(ctx.rec_p), 1)
        case.assertEqual(os.environ["AR_ROLE"], "reviewer")
        case.assertEqual(os.environ["AR_PASEO_AGENT_ID"], ctx.rev_binding.agent_id)
        case.assertEqual(os.environ[EXPLAINER_BINDING_ENV], "explainer-leak")
    case.assertEqual(seen_in_run[0][0], ctx.parsed_child)
    case.assertFalse(seen_in_run[0][1])
    case.assertNotIn(ctx.cur_agent_id, seen_in_run[0][2])
    case.assertNotIn("AR_PASEO_AGENT_ID", seen_in_run[0][2])

    for bad_label, bad_patch, is_daemon in (
        ("retired", {"retiredBy": {"caller": "mgr"}}, False),
        (
            "closing",
            {
                "leafArchive": {
                    "closing": True,
                    "taskDocumentRef": ctx.receipt["selection"]["taskDocumentRef"],
                }
            },
            False,
        ),
        ("wrong_role", {"role": "reviewer"}, False),
        ("bad_uuid", {"agentId": "not-a-uuid"}, False),
        ("non_runnable", {"status": "failed"}, False),
        (
            "daemon_pid_mismatch",
            {"pipelineProcess": {"pid": 999999, "startTicks": 1, "bootId": "x"}},
            True,
        ),
    ):
        bad_p = ctx.rec_p.with_name(f"bad-{bad_label}.json")
        bad_p.write_text(json.dumps({**ctx.receipt, **bad_patch}), encoding="utf-8")
        with patch(
            "agents_remember.cli.curate_execution.run_curation_pipeline",
            side_effect=AssertionError(f"must not run for {bad_label}"),
        ):
            case.assertEqual(execute_pipeline_receipt(bad_p, daemonized=is_daemon), 1, bad_label)


def _check_4b_observed_choices_and_drift(case: unittest.TestCase) -> None:
    with case.subTest("4B_observed_choices_and_effort_drift"):
        oai_with_eff = CuratorProfileSettings(
            kind="openai_compatible",
            base_url="http://127.0.0.1:8080/v1",
            model="qwen3-32b",
            max_context=65536,
            extra_body={"reasoning_effort": "high", "temperature": 0.2},
        )
        oai_no_eff = CuratorProfileSettings(
            kind="openai_compatible",
            base_url="http://127.0.0.1:8080/v1",
            model="qwen3-32b",
            max_context=65536,
            extra_body={"temperature": 0.2},
        )
        host_no_model = CuratorProfileSettings(
            kind="host_seat", harness="claude", model=None, effort="medium", max_context=200000
        )
        case.assertEqual(pipeline_profile_observed_effort(oai_with_eff), "high")
        case.assertIsNone(pipeline_profile_observed_effort(oai_no_eff))
        case.assertEqual(pipeline_profile_observed_effort(host_no_model), "medium")

        rec_obs: dict[str, Any] = {
            "pipelineProfile": "CloudAlias",
            "pipelineLaunchSpec": {"profileModel": None, "profileEffort": "medium"},
            "choices": {
                "agent": {"value": CURATOR_PIPELINE_HARNESS, "source": "our settings"},
                "model": {"value": "CloudAlias", "source": "our settings"},
            },
        }
        apply_observed_pipeline_choices(rec_obs)
        case.assertEqual(rec_obs["choices"]["agent"]["observedValue"], CURATOR_PIPELINE_HARNESS)
        case.assertNotIn("observedValue", rec_obs["choices"]["model"])
        case.assertEqual(rec_obs["choices"]["effort"]["observedValue"], "medium")

        base_spec = {
            "profileKind": "openai_compatible",
            "profileTarget": "http://127.0.0.1:8080/v1",
            "profileModel": "qwen3-32b",
            "profileEffort": "high",
        }
        _verify_profile_identity("LocalQwen", oai_with_eff, base_spec)
        with case.assertRaisesRegex(ValueError, "effort drifted"):
            _verify_profile_identity("LocalQwen", oai_no_eff, base_spec)
        with case.assertRaisesRegex(ValueError, "effort drifted"):
            _verify_profile_identity(
                "LocalQwen",
                oai_with_eff,
                {k: v for k, v in base_spec.items() if k != "profileEffort"},
            )


def _assert_4c_retire_replace_and_spawn_fail(case: unittest.TestCase, ctx: Any) -> None:
    dead_running = {
        **ctx.opened,
        "pipelineProcess": {"pid": 999999, "startTicks": 1, "bootId": "old-boot"},
    }
    ctx.rec_p.write_text(json.dumps(dead_running), encoding="utf-8")
    sibling_id = str(uuid.uuid4())
    publish_receipt_role_agent(ctx.config, {**dead_running, "agentId": sibling_id})
    seat_stub = SimpleNamespace(
        receipt=dead_running,
        agent_id=ctx.held_id,
        path=ctx.rec_p,
        answer=lambda ok, st, dt, **kw: {"ok": ok, "status": st, "detail": dt, **kw},
    )
    ret = _retire_pipeline_seat(
        ctx.config,
        cast(Any, seat_stub),
        cast(Any, SimpleNamespace(role="manager", agent_id=str(uuid.uuid4()))),
        cast(Any, SimpleNamespace(interrupt_turn=False, reason="process gone")),
    )
    case.assertEqual((ret["ok"], ret["status"]), (True, "retired"))
    case.assertNotIn(ctx.held_id, read_role_agents(ctx.paseo_home))
    case.assertIn(sibling_id, read_role_agents(ctx.paseo_home))

    pred_id = str(uuid.uuid4())
    pred_rec = {
        **ctx.held_rec,
        "requestId": str(uuid.uuid4()),
        "agentId": pred_id,
        "status": "completed",
    }
    ctx.rec_p.write_text(json.dumps(pred_rec), encoding="utf-8")
    publish_receipt_role_agent(ctx.config, pred_rec)
    reconcile_pipeline_leaf_occupancy(
        ctx.config,
        ctx.rec_p,
        pred_rec,
        SimpleNamespace(
            started_by=None,
            replaces_agent_id=pred_id,
            interrupt_turn=False,
            request_id=str(uuid.uuid4()),
        ),
    )
    case.assertNotIn(pred_id, read_role_agents(ctx.paseo_home))
    case.assertIn(sibling_id, read_role_agents(ctx.paseo_home))

    direct_req = RoleDispatchRequest.model_validate(
        {**ctx.sel, "requestId": str(uuid.uuid4()), "action": "start"}
    )
    direct_ctx = resolve_role_launch_context(ctx.config, direct_req)
    ctx.rec_p.unlink(missing_ok=True)
    with (
        patch.dict(os.environ, ctx.env),
        patch(
            "agents_remember.cli.role_pipeline_dispatch._resolve_workspace",
            return_value=_workspace_stub(ctx.contract),
        ),
        patch(
            "agents_remember.cli.role_pipeline_dispatch.spawn_pipeline_execution",
            side_effect=RuntimeError("boom"),
        ),
        case.assertRaises(HTTPException),
    ):
        start_pipeline_curator_execution(
            ctx.config,
            direct_ctx,
            direct_req,
            PipelineStartContext(None, False, ctx.rec_p, "dig-fail"),
        )
    failed_rec = json.loads(ctx.rec_p.read_text(encoding="utf-8"))
    case.assertEqual(failed_rec["stopReason"], "spawn_failed")
    case.assertNotIn(failed_rec["agentId"], read_role_agents(ctx.paseo_home))
    case.assertIn(sibling_id, read_role_agents(ctx.paseo_home))


def _check_4c_publish_retire_and_replace(case: unittest.TestCase) -> None:
    with (
        case.subTest("4C_publish_retire_gone_and_replace_unpublish"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, _task_dir, env = _setup_temp_env(root)
        paseo_home = root / "paseo-home"
        write_runtime_block(
            config.config_path,
            PaseoRuntimeSettings(
                install_prefix=root / "prefix",
                home=paseo_home,
                listen="127.0.0.1:6820",
                providers={},
                embed=(),
            ),
        )
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        req = RoleDispatchRequest.model_validate(
            {**sel, "requestId": str(uuid.uuid4()), "action": "start"}
        )
        ctx = resolve_role_launch_context(config, req)
        rec_p = _receipt_path(config, RoleSelection.model_validate(sel))
        rec_p.parent.mkdir(parents=True, exist_ok=True)
        with (
            patch.dict(os.environ, env),
            patch(
                "agents_remember.cli.role_pipeline_dispatch._resolve_workspace",
                return_value=_workspace_stub(contract),
            ),
        ):
            resp = start_pipeline_curator_execution(
                config, ctx, req, PipelineStartContext(None, True, rec_p, "dig-held")
            )
        assert resp is not None and resp.status_code == 200
        held_rec = json.loads(rec_p.read_text(encoding="utf-8"))
        held_id = held_rec["agentId"]
        case.assertTrue(is_minted_agent_id(held_id))
        case.assertIn(held_id, read_role_agents(paseo_home))

        def _fake_open_spawn(_rp: Path, *, publish_identity: Any, **_kw: Any) -> dict[str, Any]:
            ident = {"pid": 5151, "startTicks": 77, "bootId": "boot-open"}
            publish_identity(ident)
            return ident

        batch_stub = SimpleNamespace(config=config, path=rec_p, receipt=held_rec, agent_id=held_id)
        with patch(
            "agents_remember.cli.role_pipeline_intake.spawn_pipeline_execution", _fake_open_spawn
        ):
            case.assertIsNone(_spawn_opened_pipeline(batch_stub, _write_receipt, lambda _r: False))
        opened = json.loads(rec_p.read_text(encoding="utf-8"))
        case.assertEqual(opened["choices"]["agent"]["observedValue"], CURATOR_PIPELINE_HARNESS)
        case.assertEqual(opened["choices"]["model"]["observedValue"], "qwen")
        case.assertIn(held_id, read_role_agents(paseo_home))
        _assert_4c_retire_replace_and_spawn_fail(
            case,
            SimpleNamespace(
                config=config,
                contract=contract,
                env=env,
                paseo_home=paseo_home,
                sel=sel,
                rec_p=rec_p,
                held_rec=held_rec,
                opened=opened,
                held_id=held_id,
            ),
        )


def run_pipeline_identity_regressions(case: unittest.TestCase) -> None:
    """Execute 4A/4B/4C detached pipeline identity, choice, and registry regressions."""
    _check_4a_spawn_and_runner_isolation(case)
    _check_4b_observed_choices_and_drift(case)
    _check_4c_publish_retire_and_replace(case)
