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
from agents_remember.application.curation_pipeline.lease import acquire_curation_writer_lease
from agents_remember.application.curation_pipeline.orchestrator import CurationRunResult
from agents_remember.application.role_launch_context import resolve_role_launch_context
from agents_remember.canvas.explainer_binding import EXPLAINER_BINDING_ENV
from agents_remember.cli.paseo_launch import build_launch_call
from agents_remember.cli.paseo_role_recipients import is_minted_agent_id
from agents_remember.cli.pipeline import curate_outcome as pipeline_outcome
from agents_remember.cli.pipeline import recovery_index as pipeline_recovery
from agents_remember.cli.pipeline import worker_lifecycle as pipeline_lifecycle
from agents_remember.cli.pipeline.curate_execution import (
    _verify_profile_identity,
    execute_pipeline_receipt,
)
from agents_remember.cli.pipeline.delivery_ledger import attach_candidate_handoff_intent
from agents_remember.cli.pipeline.dispatch import (
    PipelineStartContext,
    start_pipeline_curator_execution,
)
from agents_remember.cli.pipeline.intake import INTAKE_STANDALONE_DASHBOARD
from agents_remember.cli.pipeline.observer_journal import (
    ObserverBindingSpec,
    pipeline_journal_path,
    write_observer_binding,
)
from agents_remember.cli.pipeline.process_control import (
    RELEASE_BYTE,
    PipelineSpawnOptions,
    _running_transition_reducer,
    pipeline_receipt_agent_binding,
    pipeline_receipt_environment,
    read_process_identity,
    spawn_pipeline_execution,
    spawn_pipeline_worker,
)
from agents_remember.cli.pipeline.seat_store import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    InnerSeatLedger,
    ObserverState,
    PipelineReceiptError,
    PipelineSeatStore,
    SeatIdentityGuard,
    apply_observed_pipeline_choices,
    pipeline_profile_observed_effort,
)
from agents_remember.cli.pipeline.worker_lifecycle import (
    PipelineTeardownOptions,
    reconcile_pipeline_leaf_occupancy,
    settle_pipeline_inner_seats,
    teardown_pipeline_seat,
)
from agents_remember.cli.role_activity import publish_receipt_role_agent
from agents_remember.cli.role_launch_archive import (
    LeafAgentArchive,
    _is_uncreated_deferred_held,
)
from agents_remember.cli.role_launch_liveness import _Replacement
from agents_remember.cli.role_launch_receipts import RECEIPT_SCHEMA, _archive_receipt, _receipt_path
from agents_remember.cli.role_retire import _retire_pipeline_seat, retire_native_seat
from agents_remember.cli.role_retirement_receipt import Retirement
from agents_remember.kernel._agentic_settings_core import (
    CURATOR_PIPELINE_HARNESS,
    CuratorProfileSettings,
)
from agents_remember.models.host.port import (
    AgentReading,
    SeatArchiveReply,
    SeatChoices,
    SeatLaunch,
    WorkspacePlacement,
)
from agents_remember.models.role_launcher import RoleDispatchRequest, RoleSelection
from agents_remember.models.structural.agent import RetireChildRequest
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
                patch(
                    "agents_remember.cli.pipeline.process_control.subprocess.Popen",
                    _CapturingPopen,
                ),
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
        patch("agents_remember.cli.pipeline.curate_execution.load_config", return_value=ctx.config),
        patch(
            "agents_remember.cli.pipeline.curate_execution.run_curation_pipeline",
            side_effect=_spy_run,
        ),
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
            "agents_remember.cli.pipeline.curate_execution.run_curation_pipeline",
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
        _Replacement(None, pred_id, False, str(uuid.uuid4())),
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
            "agents_remember.cli.pipeline.dispatch._resolve_workspace",
            return_value=_workspace_stub(ctx.contract),
        ),
        patch(
            "agents_remember.cli.pipeline.process_control.spawn_pipeline_execution",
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
                "agents_remember.cli.pipeline.dispatch._resolve_workspace",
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

        with patch(
            "agents_remember.cli.pipeline.process_control.spawn_pipeline_execution",
            _fake_open_spawn,
        ):
            spawn_res = spawn_pipeline_worker(
                config, rec_p, held_rec, PipelineSpawnOptions(mode="opened_held")
            )
            case.assertTrue(spawn_res.ok)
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


def _make_canonical_pipe_receipt(
    contract: Any, sel: dict[str, Any], **overrides: Any
) -> dict[str, Any]:
    aid, rid = str(uuid.uuid4()), str(uuid.uuid4())
    base: dict[str, Any] = {
        "schema": RECEIPT_SCHEMA,
        "requestId": rid,
        "agentId": aid,
        "role": "curator",
        "status": "completed",
        "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
        "heldStoreGeneration": 0,
        "repairRound": 1,
        "selection": sel,
        "innerSeatIds": [],
        "uncertainInnerSeatIds": [],
        "hostAgentExists": False,
        "workspace": {
            "path": contract.worktree_group.as_posix(),
            "contractPath": contract.contract_path.as_posix(),
            "lifecycleId": contract.lifecycle_id,
            "memoryRoot": contract.memory_worktree.as_posix() if contract.memory_worktree else "",
        },
        "report": {
            "path": (contract.worktree_group / "curator-report.md").as_posix(),
            "canonicalPath": (contract.worktree_group / "curator-report.md").as_posix(),
        },
        "execution": {"kind": GUIDED_PIPELINE_EXECUTION_KIND, "agentId": aid},
    }
    base.update(overrides)
    return base


def _check_4d_teardown_identity_and_refusal(case: unittest.TestCase) -> None:
    with (
        case.subTest("4D_concurrent_retry_protects_successor_and_inner_seats"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, _task_dir, _env = _setup_temp_env(root)
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        rec_p = _receipt_path(config, RoleSelection.model_validate(sel))
        rec_p.parent.mkdir(parents=True, exist_ok=True)
        occ_a = _make_canonical_pipe_receipt(contract, sel)
        ObserverState("attached", "prior").apply_to_receipt(occ_a)
        PipelineSeatStore.create_new(rec_p, occ_a)
        occ_b = _make_canonical_pipe_receipt(
            contract, sel, status="held", heldSeat=True, hostAgentExists=False, execution={}
        )
        occ_b["innerSeatIds"] = ["b-inner-1"]
        opts = PipelineTeardownOptions(
            reason="retire", intent=Retirement("manager", str(uuid.uuid4()), "retire", "done")
        )

        def _concurrent_retry(*_args: Any) -> Any:
            with patch(
                "agents_remember.cli.pipeline.worker_lifecycle.settle_outer_observer_seat",
                return_value=SimpleNamespace(settled=True, status="archived"),
            ):
                retry_res = teardown_pipeline_seat(config, rec_p, occ_a, opts)
                case.assertEqual(retry_res.status, "retired")
                assert retry_res.receipt is not None
                _archive_receipt(rec_p, retry_res.receipt)
                case.assertTrue(PipelineSeatStore.create_new(rec_p, occ_b))
            return SimpleNamespace(settled=True, status="archived")

        with (
            patch(
                "agents_remember.cli.pipeline.worker_lifecycle.settle_outer_observer_seat",
                side_effect=_concurrent_retry,
            ),
            patch(
                "agents_remember.cli.pipeline.worker_lifecycle.unpublish_receipt_role_agent"
            ) as unpub,
        ):
            orig = teardown_pipeline_seat(config, rec_p, occ_a, opts)
        case.assertEqual((orig.ok, orig.status), (False, "receipt-changed"))
        live_b = PipelineSeatStore.read_locked(rec_p)
        assert live_b is not None
        case.assertEqual(live_b["agentId"], occ_b["agentId"])
        case.assertIsNone(live_b.get("retiredBy"))
        case.assertNotIn(occ_b["agentId"], [call.args[1] for call in unpub.call_args_list])

        # Inner-seat walk bound to A must never archive B's inner seats.
        called: list[str] = []
        spy_host = SimpleNamespace(
            archive_seat=lambda _c, sid: (
                called.append(sid) or SeatArchiveReply(sid, True, True, False, None, "archived")
            )
        )
        inner_res = settle_pipeline_inner_seats(
            config, rec_p, host=cast(Any, spy_host), expected_receipt=occ_a
        )
        case.assertEqual((inner_res.host_calls, called), (0, []))


def _check_4d_side_effect_free_refusal(case: unittest.TestCase) -> None:
    with (
        case.subTest("4D_side_effect_free_refusal_preserves_concurrent_terminal_commit"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, _task_dir, _env = _setup_temp_env(root)
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        for reason in ("retire", "replace"):
            rec_p = root / f"live-{reason}.json"
            running = _make_canonical_pipe_receipt(
                contract,
                sel,
                status="running",
                pipelineProcess={"pid": 123, "startTicks": 456, "bootId": "abc"},
            )
            PipelineSeatStore.create_new(rec_p, running)
            commits: list[bool] = []

            def _liveness(
                _rec: Any,
                *,
                path: Path = rec_p,
                snap: dict[str, Any] = running,
                log: list[bool] = commits,
            ) -> str:
                committed = pipeline_outcome._commit_terminal_receipt(
                    path,
                    snap,
                    {"status": "completed", "stopReason": "done", "detail": "done"},
                    root / "report.md",
                )
                log.append(committed is not None)
                return "alive"

            with patch(
                "agents_remember.cli.pipeline.worker_lifecycle.pipeline_process_liveness",
                side_effect=_liveness,
            ):
                res = teardown_pipeline_seat(
                    config,
                    rec_p,
                    running,
                    PipelineTeardownOptions(
                        reason=reason,  # type: ignore[arg-type]
                        interrupt_turn=False,
                        intent=Retirement("manager", str(uuid.uuid4()), reason, "done"),
                    ),
                )
            case.assertEqual(commits, [True])
            case.assertEqual(
                (res.ok, res.status, res.held_cleared), (False, "agent-in-turn", False)
            )
            saved = PipelineSeatStore.read_locked(rec_p)
            assert saved is not None
            case.assertEqual(saved["status"], "completed")
            case.assertNotIn("retireIntent", saved)


def _check_4e_archive_owner_reconcile_and_debt(case: unittest.TestCase) -> None:
    with (
        case.subTest("4E_owner_reconcile_closing_retry_and_conflict_debt"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, _task_dir, _env = _setup_temp_env(root)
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
        rec_p = _receipt_path(config, RoleSelection.model_validate(sel))
        rec_p.parent.mkdir(parents=True, exist_ok=True)
        mgr_id = str(uuid.uuid4())
        mgr_env = AgentBinding(
            agent_id=mgr_id,
            role="manager",
            request_id=str(uuid.uuid4()),
            report_path=(root / "mgr.md").as_posix(),
            master_ref=TaskDocumentRef(repository="demo-repo", path="261210_demo/task.json"),
        ).environment()
        down_host = SimpleNamespace(
            archive_seat=lambda _c, sid: SeatArchiveReply(sid, True, False, False, "down", "down"),
            probe_seat=lambda _c, _sid, _t: AgentReading(
                reachable=True, found=True, archived=False
            ),
        )
        up_host = SimpleNamespace(
            archive_seat=lambda _c, sid: SeatArchiveReply(sid, True, True, False, None, "ok"),
            probe_seat=lambda _c, _sid, _t: AgentReading(reachable=True, found=True, archived=True),
        )
        _assert_closing_owner_retry_and_archive_reconcile(
            case,
            SimpleNamespace(
                config=config,
                contract=contract,
                paseo_home=paseo_home,
                sel=sel,
                rec_p=rec_p,
                mgr_id=mgr_id,
                mgr_env=mgr_env,
                down_host=down_host,
                up_host=up_host,
            ),
        )


def _assert_closing_owner_retry_and_archive_reconcile(case: unittest.TestCase, ctx: Any) -> None:
    rec = _make_canonical_pipe_receipt(ctx.contract, ctx.sel, innerSeatIds=["inner-owed"])
    PipelineSeatStore.create_new(ctx.rec_p, rec)
    publish_receipt_role_agent(ctx.config, rec)
    pipeline_recovery.register_pipeline_recovery_path(ctx.config.coordination_root, ctx.rec_p, rec)
    ret_req = RetireChildRequest(role="curator", agent_id=rec["agentId"], reason="owner cleanup")
    with patch(
        "agents_remember.cli.pipeline.worker_lifecycle.host_port", return_value=ctx.down_host
    ):
        first = retire_native_seat(ctx.config, ret_req, environment=ctx.mgr_env)
    case.assertEqual((first["ok"], first["status"]), (False, "host-unreachable"))
    PipelineSeatStore.transition(
        ctx.rec_p,
        SeatIdentityGuard.from_receipt(rec, allow_retire_intent=True),
        lambda cur: {
            **cur,
            "leafArchive": {"closing": True, "taskDocumentRef": ctx.sel["taskDocumentRef"]},
        },
        archive_update=True,
    )
    with patch("agents_remember.cli.pipeline.worker_lifecycle.host_port", return_value=ctx.up_host):
        retried = retire_native_seat(ctx.config, ret_req, environment=ctx.mgr_env)
    case.assertEqual((retried["ok"], retried["status"]), (True, "retired"))
    case.assertNotIn(rec["agentId"], read_role_agents(ctx.paseo_home))

    rec2 = _make_canonical_pipe_receipt(ctx.contract, ctx.sel, innerSeatIds=["inner-2"])
    attach_candidate_handoff_intent(
        rec2, code_tree="a" * 40, memory_tree="b" * 40, report_path="r.md"
    )
    ctx.rec_p.unlink()
    PipelineSeatStore.create_new(ctx.rec_p, rec2)
    publish_receipt_role_agent(ctx.config, rec2)
    case.assertTrue(
        pipeline_recovery.register_pipeline_recovery_path(
            ctx.config.coordination_root, ctx.rec_p, rec2
        )
    )
    ret_req2 = RetireChildRequest(role="curator", agent_id=rec2["agentId"], reason="owner kept")
    with patch(
        "agents_remember.cli.pipeline.worker_lifecycle.host_port", return_value=ctx.down_host
    ):
        case.assertFalse(retire_native_seat(ctx.config, ret_req2, environment=ctx.mgr_env)["ok"])
    with (
        patch("agents_remember.cli.pipeline.worker_lifecycle.host_port", return_value=ctx.up_host),
        patch("agents_remember.cli.role_launch_archive.host_port", return_value=ctx.up_host),
    ):
        arch_rep = LeafAgentArchive(ctx.config).archive(ctx.contract, dry_run=False)
        replay_rep = LeafAgentArchive(ctx.config).archive(ctx.contract, dry_run=False)
    case.assertEqual((arch_rep["owed"], len(arch_rep["gone"])), ([], 1))
    case.assertEqual((replay_rep["owed"], len(replay_rep["gone"])), ([], 1))
    saved2 = PipelineSeatStore.read_locked(ctx.rec_p)
    assert saved2 is not None
    case.assertEqual(
        (saved2["retiredBy"]["callerAgentId"], saved2["retiredBy"]["reason"]),
        (ctx.mgr_id, "owner kept"),
    )
    case.assertNotIn(rec2["agentId"], read_role_agents(ctx.paseo_home))
    idx_path = pipeline_recovery.recovery_index_path(ctx.config.coordination_root)
    case.assertNotIn(str(ctx.rec_p.resolve()), pipeline_recovery._read_recovery_index(idx_path))

    rec3 = _make_canonical_pipe_receipt(ctx.contract, ctx.sel)
    attach_candidate_handoff_intent(
        rec3, code_tree="a" * 40, memory_tree="b" * 40, report_path="r.md"
    )
    rec3["retireIntent"] = {"caller": "malformed-owner"}
    ctx.rec_p.unlink()
    PipelineSeatStore.create_new(ctx.rec_p, rec3)
    publish_receipt_role_agent(ctx.config, rec3)
    case.assertTrue(
        pipeline_recovery.register_pipeline_recovery_path(
            ctx.config.coordination_root, ctx.rec_p, rec3
        )
    )
    with patch("agents_remember.cli.role_launch_archive.host_port", return_value=ctx.up_host):
        owed_rep = LeafAgentArchive(ctx.config).archive(ctx.contract, dry_run=False)
    case.assertEqual((len(owed_rep["owed"]), owed_rep["gone"], owed_rep["archived"]), (1, [], []))
    case.assertIn(rec3["agentId"], read_role_agents(ctx.paseo_home))
    case.assertIn(str(ctx.rec_p.resolve()), pipeline_recovery._read_recovery_index(idx_path))


def _check_4f_uncertain_held_ledger_and_lease_order(case: unittest.TestCase) -> None:
    with (
        case.subTest("4F_uncertain_held_typed_store_with_settled_and_lease_before_binding_close"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, _task_dir, _env = _setup_temp_env(root)
        sel = {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
        }
        rec_p = _receipt_path(config, RoleSelection.model_validate(sel))
        rec_p.parent.mkdir(parents=True, exist_ok=True)
        uncertain_held = _make_canonical_pipe_receipt(contract, sel, status="held", heldSeat=True)
        ObserverState("create_uncertain", "att-1").apply_to_receipt(uncertain_held)
        case.assertFalse(_is_uncreated_deferred_held(uncertain_held, uncertain_held["agentId"]))
        PipelineSeatStore.create_new(rec_p, uncertain_held)
        absent_host = SimpleNamespace(
            archive_seat=lambda _c, sid: SeatArchiveReply(sid, False, False, False, None, "gone"),
            probe_seat=lambda _c, _sid, _t: AgentReading(
                reachable=True, found=False, archived=False
            ),
        )
        with patch(
            "agents_remember.cli.pipeline.observer_settlement.host_port", return_value=absent_host
        ):
            owed = LeafAgentArchive(config).archive(contract, dry_run=False)
        case.assertEqual((len(owed["owed"]), owed["gone"]), (1, []))

        rec_t = _make_canonical_pipe_receipt(
            contract, sel, innerSeatIds=["s1", "s2"], uncertainInnerSeatIds=["s2"]
        )
        t_path = root / "typed.json"
        PipelineSeatStore.create_new(t_path, rec_t)
        before_bytes = t_path.read_bytes()
        with case.assertRaises(PipelineReceiptError):
            PipelineSeatStore.transition(t_path, None, lambda cur: {**cur, "status": "bogus-phase"})
        with case.assertRaises(PipelineReceiptError):
            PipelineSeatStore.transition(
                t_path,
                None,
                lambda cur: {**cur, "hostAgentExists": True, "hostAgentUncertain": True},
            )
        case.assertEqual(t_path.read_bytes(), before_bytes)
        with_settled_calls: list[tuple[set[str], tuple[str, ...]]] = []
        orig_with_settled = InnerSeatLedger.with_settled

        def _spy_settled(
            self_ledger: InnerSeatLedger, archived_ids: Any, remaining_uncertain: Any = ()
        ) -> InnerSeatLedger:
            with_settled_calls.append((set(archived_ids), tuple(remaining_uncertain)))
            return orig_with_settled(self_ledger, archived_ids, remaining_uncertain)

        mixed_host = SimpleNamespace(
            archive_seat=lambda _c, sid: SeatArchiveReply(
                sid, sid == "s1", sid == "s1", False, None, "ok" if sid == "s1" else "missing"
            )
        )
        with patch.object(InnerSeatLedger, "with_settled", _spy_settled):
            in_res = settle_pipeline_inner_seats(
                config, t_path, host=cast(Any, mixed_host), expected_receipt=rec_t
            )
        case.assertEqual((in_res.archived, len(in_res.owed)), (("s1",), 1))
        case.assertEqual(with_settled_calls, [({"s1"}, ("s2",))])

        _assert_replace_lease_before_binding_close(case, config, contract, root, sel)


def _assert_replace_lease_before_binding_close(
    case: unittest.TestCase, config: Any, contract: Any, root: Path, sel: dict[str, Any]
) -> None:
    state_home = root / "xdg-state"
    with patch.dict(os.environ, {"XDG_STATE_HOME": state_home.as_posix()}):
        lease_rec = _make_canonical_pipe_receipt(contract, sel)
        jpath = pipeline_journal_path(lease_rec["agentId"], lease_rec["requestId"])
        bpath = write_observer_binding(
            ObserverBindingSpec(
                lease_rec["agentId"],
                lease_rec["requestId"],
                jpath,
                root / "lease.json",
                "261210-DM-L1",
                "LocalQwen",
            )
        )
        ObserverState("attached", "att-l", str(jpath), str(bpath)).apply_to_receipt(lease_rec)
        l_path = root / "lease.json"
        PipelineSeatStore.create_new(l_path, lease_rec)
        assert contract.memory_worktree is not None
        held_lease = acquire_curation_writer_lease(
            config.coordination_root, contract.memory_worktree
        )
        assert held_lease is not None
        try:
            with patch(
                "agents_remember.cli.pipeline.worker_lifecycle.settle_outer_observer_seat",
                side_effect=AssertionError("observer must not settle while lease is held"),
            ):
                l_res = teardown_pipeline_seat(
                    config,
                    l_path,
                    lease_rec,
                    PipelineTeardownOptions(
                        reason="replace",
                        intent=Retirement("manager", str(uuid.uuid4()), "replace", "replace"),
                    ),
                )
        finally:
            held_lease.close()
        case.assertEqual((l_res.ok, l_res.status), (False, "lease-held"))
        case.assertFalse(json.loads(bpath.read_text(encoding="utf-8"))["closed"])


def _check_4g_repair_round_advance_before_hold(case: unittest.TestCase) -> None:
    sel = {
        "role": "curator",
        "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
        "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
    }
    orig_preflight = pipeline_lifecycle._preflight_retire_or_replace
    with (
        case.subTest("4G_repair_round_advance_before_hold_stays_runnable"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, _task_dir, _env = _setup_temp_env(root)
        rec_p = root / "repair-race.json"
        r1 = _make_canonical_pipe_receipt(contract, sel, status="completed", repairRound=1)
        PipelineSeatStore.create_new(rec_p, r1)

        def _advance_round(ctx: Any, live: dict[str, Any]) -> None:
            orig_preflight(ctx, live)
            tx = PipelineSeatStore.transition(
                rec_p,
                SeatIdentityGuard.from_receipt(r1, expected_statuses=("completed",)),
                lambda cur: {**cur, "status": "starting", "repairRound": 2},
            )
            case.assertTrue(tx.committed)

        opts = PipelineTeardownOptions(
            reason="retire",
            interrupt_turn=False,
            intent=Retirement("manager", str(uuid.uuid4()), "cleanup", "done"),
        )
        with (
            patch.object(
                pipeline_lifecycle, "_preflight_retire_or_replace", side_effect=_advance_round
            ),
            patch.object(pipeline_lifecycle, "unpublish_receipt_role_agent"),
        ):
            res = teardown_pipeline_seat(config, rec_p, r1, opts)
        after = PipelineSeatStore.read_locked(rec_p)
        assert after is not None
        case.assertEqual((res.ok, res.status), (False, "receipt-changed"))
        case.assertEqual(
            (after["status"], after["repairRound"], "retireIntent" in after), ("starting", 2, False)
        )
        pid_reducer = _running_transition_reducer(
            after,
            {"pid": 321, "startTicks": 654, "bootId": "boot-r2"},
            PipelineSpawnOptions(mode="repair"),
        )
        pid_tx = PipelineSeatStore.transition(rec_p, None, pid_reducer)
        case.assertTrue(pid_tx.committed)
        assert pid_tx.receipt is not None
        case.assertEqual((pid_tx.receipt["status"], pid_tx.receipt["repairRound"]), ("running", 2))


def _check_4g_held_open_before_hold(case: unittest.TestCase) -> None:
    sel = {
        "role": "curator",
        "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
        "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
    }
    orig_preflight = pipeline_lifecycle._preflight_retire_or_replace
    with (
        case.subTest("4G_held_open_before_hold_refuses_without_transient_intent"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, _task_dir, _env = _setup_temp_env(root)
        for reason in ("retire", "replace"):
            rec_p = root / f"open-{reason}.json"
            held = _make_canonical_pipe_receipt(
                contract, sel, status="held", heldSeat=True, hostAgentExists=False, execution={}
            )
            PipelineSeatStore.create_new(rec_p, held)
            intent_seen: list[bool] = []
            commits: list[bool] = []

            def _open_between(
                ctx: Any, live: dict[str, Any], *, path: Path = rec_p, snap: dict[str, Any] = held
            ) -> None:
                orig_preflight(ctx, live)
                started = PipelineSeatStore.transition(
                    path,
                    SeatIdentityGuard.from_receipt(snap, expected_statuses=("held",)),
                    lambda cur: {**cur, "status": "starting", "repairRound": 1},
                )
                case.assertTrue(started.committed and started.receipt is not None)
                assert started.receipt is not None
                reducer = _running_transition_reducer(
                    started.receipt,
                    {"pid": 123, "startTicks": 456, "bootId": "boot-open"},
                    PipelineSpawnOptions(mode="opened_held"),
                )
                case.assertTrue(PipelineSeatStore.transition(path, None, reducer).committed)

            def _liveness(
                live: dict[str, Any],
                *,
                path: Path = rec_p,
                seen: list[bool] = intent_seen,
                log: list[bool] = commits,
            ) -> str:
                if live.get("status") != "running":
                    return "dead"
                seen.append(bool(live.get("retireIntent")))
                done = pipeline_outcome._commit_terminal_receipt(
                    path,
                    live,
                    {"status": "completed", "stopReason": "done", "detail": "done"},
                    root / "report.md",
                )
                log.append(done is not None)
                return "alive"

            opts = PipelineTeardownOptions(
                reason=reason,  # type: ignore[arg-type]
                interrupt_turn=False,
                intent=Retirement("manager", str(uuid.uuid4()), reason, "done"),
            )
            with (
                patch.object(
                    pipeline_lifecycle, "_preflight_retire_or_replace", side_effect=_open_between
                ),
                patch.object(
                    pipeline_lifecycle, "pipeline_process_liveness", side_effect=_liveness
                ),
                patch.object(pipeline_lifecycle, "unpublish_receipt_role_agent"),
            ):
                res = teardown_pipeline_seat(config, rec_p, held, opts)
            after = PipelineSeatStore.read_locked(rec_p)
            assert after is not None and res.receipt is not None
            case.assertEqual((intent_seen, commits), ([False], [True]), reason)
            case.assertEqual(
                (res.ok, res.status, res.held_cleared, res.receipt["status"]),
                (False, "agent-in-turn", False, "completed"),
                reason,
            )
            case.assertEqual(
                (after["status"], after["repairRound"], "retireIntent" in after),
                ("completed", 1, False),
                reason,
            )


def run_pipeline_identity_regressions(case: unittest.TestCase) -> None:
    """Execute 4A-4G detached pipeline identity, choice, and lifecycle regressions."""
    _check_4a_spawn_and_runner_isolation(case)
    _check_4b_observed_choices_and_drift(case)
    _check_4c_publish_retire_and_replace(case)
    _check_4d_teardown_identity_and_refusal(case)
    _check_4d_side_effect_free_refusal(case)
    _check_4e_archive_owner_reconcile_and_debt(case)
    _check_4f_uncertain_held_ledger_and_lease_order(case)
    _check_4g_repair_round_advance_before_hold(case)
    _check_4g_held_open_before_hold(case)
