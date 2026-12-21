"""Regression subtests for guided curation pipeline intake, durability, and routing."""

from __future__ import annotations

import json
import os
import signal
import tempfile
import unittest
import uuid
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from agents_remember.application.agent_binding import read_agent_binding
from agents_remember.application.curation_pipeline.backends.host_seat import (
    HostSeatBackend,
    HostSeatOptions,
)
from agents_remember.application.curation_pipeline.lease import (
    _SIGTERM_STATE,
    TerminationRequested,
    curation_lease_path,
    defer_sigterm_during_commit,
    sigterm_guard,
)
from agents_remember.application.curation_pipeline.orchestrator import (
    CurationRunResult,
    _reconcile_finalize_status,
    run_curation_pipeline,
)
from agents_remember.canvas.explainer_binding import EXPLAINER_BINDING_ENV
from agents_remember.cli.paseo_host import PaseoHost
from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.pipeline import curate_execution as ce
from agents_remember.cli.pipeline import curate_outcome as out
from agents_remember.cli.pipeline import delivery_handoff as handoff
from agents_remember.cli.pipeline import intake
from agents_remember.cli.pipeline import memory_pass as mpass
from agents_remember.cli.pipeline import options as opts
from agents_remember.cli.pipeline import process_control as pctrl
from agents_remember.cli.pipeline import seat_store as store
from agents_remember.cli.pipeline import worker_lifecycle as wl
from agents_remember.cli.role_launch_archive import LeafAgentArchive
from agents_remember.cli.role_launch_liveness import _reconcile_prior_execution
from agents_remember.cli.role_launch_receipts import RECEIPT_SCHEMA, _receipt_path
from agents_remember.cli.role_message_delivery import _candidate_state, _Refused
from agents_remember.cli.role_retire import _retire_pipeline_seat
from agents_remember.cli.role_retirement_receipt import Retirement
from agents_remember.kernel.agentic_settings import (
    CURATOR_PIPELINE_HARNESS,
    CuratorProfileSettings,
    agentic_settings_path,
    load_agentic_settings,
)
from agents_remember.models.curation_pipeline import HostSeatProfileConfig, LLMCallRequest
from agents_remember.models.host.port import (
    AgentReading,
    HostRuntime,
    MessageDelivery,
    SeatArchiveReply,
    bind_host_port,
)
from agents_remember.models.role_launch import LaunchOutcome
from agents_remember.models.role_launcher import RoleDispatchRequest, RoleSelection
from agents_remember.tasks import TaskDocument
from agents_remember.tasks.route_review import (
    ReviewRound,
    ReviewState,
    RouteReviewRecord,
    RouteReviewUnit,
    RouteReviewVerdict,
)
from agents_remember.worktrees.review_history import begin_task_review, record_task_review
from curator_pipeline_routing_support import _setup_temp_env

_CE = "agents_remember.cli.pipeline.curate_execution"
_PipelineIntakeError = intake.PipelineIntakeError
_PipelineExecutionError = store.PipelineExecutionError
_INTAKE_CHECKED = intake.INTAKE_REVIEWER_CHECKED
_INTAKE_STANDALONE = intake.INTAKE_STANDALONE_DASHBOARD
_GUIDED_KIND = store.GUIDED_PIPELINE_EXECUTION_KIND
_LEAF_SEL: dict[str, Any] = {
    "role": "curator",
    "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
    "taskDocumentRef": {"repository": "demo-repo", "path": "261210_demo/01_leaf.json"},
}


def _leaf_rec_path(config: Any) -> Path:
    return _receipt_path(config, RoleSelection.model_validate(_LEAF_SEL))


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _read_json(path: Path) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))


def _mark_closing(rec_p: Path, rec: Mapping[str, Any]) -> bool:
    return store.PipelineSeatStore.transition(
        rec_p,
        store.SeatIdentityGuard.from_receipt(rec),
        lambda cur: {
            **cur,
            "leafArchive": {"closing": True, "taskDocumentRef": _LEAF_SEL["taskDocumentRef"]},
        },
        archive_update=True,
    ).committed


class _StubCloudHost:
    def __init__(
        self,
        *,
        on_build: Any = None,
        on_launch: Any = None,
        archive_reply: SeatArchiveReply | None = None,
    ) -> None:
        self._on_build, self._on_launch, self._archive_reply = on_build, on_launch, archive_reply

    def host_denied_tools(self, *_a: Any) -> tuple[str, ...]:
        return ()

    def build_launch(self, launch: Any) -> dict[str, Any]:
        if self._on_build is not None:
            self._on_build(launch)
        return {"agentId": launch.agent_id, "serverExclusion": {"ok": True}}

    def keeps_tool_copy_out(self, _r: Any) -> bool:
        return True

    def run_launch(self, *_a: Any, **_kw: Any) -> LaunchOutcome:
        if self._on_launch is not None:
            return cast(LaunchOutcome, self._on_launch())
        return LaunchOutcome(kind="no-answer", code="timeout", message="workspace timeout")

    def archive_seat(self, *_a: Any) -> SeatArchiveReply:
        if self._archive_reply is not None:
            return self._archive_reply
        raise AssertionError("pre-create failure should not need host archive")


def _cloud_backend(config: Any, host: Any, scratch: Path, on_seat_change: Any) -> HostSeatBackend:
    prof = HostSeatProfileConfig(
        harness="claude", model="claude-sonnet-4-5", max_context=200000, max_tokens=8192
    )
    return HostSeatBackend(
        config=config,
        profile=prof,
        options=HostSeatOptions(host=host, scratch_parent=scratch, on_seat_change=on_seat_change),
    )


def _make_pipeline_receipt(
    world: tuple[Any, Any, Path],
    *,
    status: str = "running",
    intake_mode: str = _INTAKE_STANDALONE,
    profile_kind: str = "openai_compatible",
    **extra: Any,
) -> tuple[Path, dict[str, Any]]:
    config, contract, task_dir = world
    req_id = str(extra.pop("requestId", uuid.uuid4()))
    report_p = task_dir / "notes" / "reports" / "role-launch" / f"261210-DM-L1-curator-{req_id}.md"
    rec: dict[str, Any] = {
        "schema": RECEIPT_SCHEMA,
        "requestId": req_id,
        "role": "curator",
        "agentId": str(extra.pop("agentId", uuid.uuid4())),
        "status": status,
        "heldStoreGeneration": 0,
        "executionKind": _GUIDED_KIND,
        "pipelineProfile": "LocalQwen",
        "intakeMode": intake_mode,
        "repairRound": 1,
        "selection": _LEAF_SEL,
        "report": {"path": report_p.as_posix(), "canonicalPath": report_p.as_posix()},
        "pipelineLaunchSpec": {
            "profileName": "LocalQwen",
            "profileKind": profile_kind,
            "configPath": config.config_path.as_posix(),
            "contractPath": contract.contract_path.as_posix(),
            "worktreeGroup": contract.worktree_group.as_posix(),
            "coordinationRoot": config.coordination_root.as_posix(),
            "repoId": "demo-repo",
            "leafId": "261210-DM-L1",
            "reportPath": report_p.as_posix(),
        },
        **extra,
    }
    return report_p, rec


def _code_state(
    verdict: RouteReviewVerdict | None,
    *,
    producer_confirmed: bool | None = True,
    findings_remain: bool = False,
) -> ReviewState:
    return ReviewState(
        round=1,
        pending=False,
        remainingFindingIds=[],
        candidateIdentity="cid-1",
        recordedRounds=[
            ReviewRound(
                round=1,
                kind="code",
                verdict=verdict,
                findingsRemain=findings_remain,
                producerChecksConfirmed=producer_confirmed,
                verdictRef="role-reports/reviewer/r1.md",
            )
        ],
    )


def _check_group1_verdicts_and_intake(case: unittest.TestCase) -> None:
    with case.subTest("group1_canonical_review_state_pass_and_trigger_check"):
        for bad in (
            _code_state("block"),
            _code_state(None),
            _code_state("pass", producer_confirmed=False),
            _code_state("pass", producer_confirmed=None),
        ):
            with case.assertRaises(_PipelineIntakeError):
                intake._validate_review_state_pass(bad)
        for good_verdict in ("pass", "pass-with-notes"):
            st = _code_state(cast(RouteReviewVerdict, good_verdict))
            case.assertEqual(
                intake._validate_review_state_pass(st), (1, "role-reports/reviewer/r1.md", "cid-1")
            )
            case.assertEqual(
                intake.validate_canonical_code_pass_state(st), (1, "role-reports/reviewer/r1.md")
            )
        # Legal same-round correction keeps historical findingsRemain=True with current pass.
        corrected = _code_state("pass", producer_confirmed=True, findings_remain=True)
        case.assertEqual(
            intake.validate_canonical_code_pass_state(corrected), (1, "role-reports/reviewer/r1.md")
        )
        with case.assertRaises(_PipelineIntakeError):
            intake._verify_reviewer_trigger_messages(
                [{"senderAgentId": "rev-1", "senderRole": "reviewer", "text": "Please start"}],
                reviewer_id="rev-1",
                verdict_ref="role-reports/reviewer/r2_pass.md",
            )


def _check_group2_binding_delivery_and_routing(case: unittest.TestCase) -> None:
    eq = case.assertEqual
    with (
        case.subTest("group2_curator_binding_terminal_first_and_routing"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, task_dir, env = _setup_temp_env(root)
        report_p, receipt = _make_pipeline_receipt((config, contract, task_dir), status="completed")
        req_id, agent_id = receipt["requestId"], receipt["agentId"]
        env_leak = {
            "AR_ROLE": "manager",
            "AR_PASEO_AGENT_ID": "parent-mgr",
            EXPLAINER_BINDING_ENV: "explainer-leak",
        }
        with patch.dict(os.environ, env_leak):
            sender_env = pctrl.pipeline_receipt_environment(receipt)
            case.assertNotIn(EXPLAINER_BINDING_ENV, sender_env)
            parsed = read_agent_binding(sender_env)
            assert parsed is not None and parsed.task_ref is not None
            eq(
                (parsed.role, parsed.agent_id, parsed.request_id, parsed.task_ref.path),
                ("curator", agent_id, req_id, "261210_demo/01_leaf.json"),
            )
        queued = handoff._interpret_delivery_answer(
            config,
            receipt,
            "rev-1",
            {"status": "held", "heldMessageId": "hm-99"},
            handoff.CandidateArtifacts("c" * 40, "m" * 40, report_p.as_posix()),
        )
        eq(
            (
                queued["handoffDelivered"],
                queued["deliveryState"],
                queued["heldMessageId"],
                queued["pendingDelivery"]["heldMessageId"],
            ),
            (False, "queued", "hm-99", "hm-99"),
        )

        class _FailHost:
            def read_seat(self, *_a: Any) -> Any:
                raise AssertionError("Must not call host_port().read_seat on pipeline receipt")

        with patch("agents_remember.cli.role_message_delivery.host_port", return_value=_FailHost()):
            eq(_candidate_state(config, receipt), ("live", agent_id))

        rec_p = _leaf_rec_path(config)
        _write_json(rec_p, {**receipt, "status": "running"})
        seen: list[str] = []

        def _spy_deliver(_cfg: Any, committed: Any, **_kw: Any) -> dict[str, Any]:
            seen.append(str(_read_json(rec_p).get("status")))
            eq(committed["status"], "completed")
            return {
                "handoffDelivered": False,
                "deliveryState": "queued",
                "heldMessageId": "hm-42",
                "pendingDelivery": {"state": "queued", "heldMessageId": "hm-42"},
            }

        fake_ok = CurationRunResult(
            True,
            "completed",
            "completed",
            req_id,
            "261210-DM-L1",
            root.as_posix(),
            computation_ok=True,
            evidence_flushed=True,
            inner_seats_archived=True,
        )
        with (
            patch.dict(os.environ, env),
            patch(f"{_CE}.load_config", return_value=config),
            patch(f"{_CE}.run_curation_pipeline", return_value=fake_ok),
            patch(f"{_CE}.deliver_candidate_to_reviewer", side_effect=_spy_deliver),
        ):
            eq(ce.execute_pipeline_receipt(rec_p), 0)
        po = _read_json(rec_p)["pipelineOutcome"]
        eq((seen, po["heldMessageId"], po["handoffDelivered"]), (["completed"], "hm-42", False))


def _check_group3_4_drift_and_sigterm(case: unittest.TestCase) -> None:
    with (
        case.subTest("group3_4_drift_memory_pass_and_sigterm"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, task_dir, env = _setup_temp_env(root)
        # Lock-free SIGTERM handler must not deadlock inside defer_sigterm_during_commit().
        with (
            sigterm_guard(),
            case.assertRaises(TerminationRequested),
            defer_sigterm_during_commit(),
        ):
            _SIGTERM_STATE.handle(signal.SIGTERM, None)
            case.assertTrue(_SIGTERM_STATE.sigterm_received)

        # Profile kind drift & unreadable tree capture fail closed.
        _, drift_rec = _make_pipeline_receipt(
            (config, contract, task_dir), status="running", profile_kind="host_seat"
        )
        req_id = drift_rec["requestId"]
        rec_p = _leaf_rec_path(config)
        _write_json(rec_p, drift_rec)
        with patch.dict(os.environ, env), patch(f"{_CE}.load_config", return_value=config):
            case.assertEqual(ce.execute_pipeline_receipt(rec_p), 1)
        case.assertIn("drifted", _read_json(rec_p)["detail"])

        # TerminationRequested preserves real evidence_flushed=False from orchestrator.
        drift_rec["pipelineLaunchSpec"]["profileKind"] = "openai_compatible"
        _write_json(rec_p, drift_rec)
        term_err = TerminationRequested(
            "stopped",
            run_result=CurationRunResult(
                False,
                "stopped",
                "terminated",
                req_id,
                "261210-DM-L1",
                root.as_posix(),
                computation_ok=False,
                evidence_flushed=False,
                inner_seats_archived=True,
            ),
        )
        with (
            patch.dict(os.environ, env),
            patch(f"{_CE}.load_config", return_value=config),
            patch(f"{_CE}.run_curation_pipeline", side_effect=term_err),
        ):
            case.assertEqual(ce.execute_pipeline_receipt(rec_p), 1)
        case.assertFalse(_read_json(rec_p)["pipelineOutcome"]["evidenceFlushed"])

        # Prior PASS while a new memory review round is pending must be refused.
        rev_sel = {**_LEAF_SEL, "role": "reviewer"}
        _write_json(
            _receipt_path(config, RoleSelection.model_validate(rev_sel)),
            {
                "schema": RECEIPT_SCHEMA,
                "role": "reviewer",
                "agentId": "rev-pending",
                "status": "running",
                "selection": rev_sel,
            },
        )
        leaf_json = task_dir / "01_leaf.json"
        leaf_data = _read_json(leaf_json)
        leaf_data["memoryReviewState"] = {
            "round": 2,
            "pending": True,
            "remainingFindingIds": [],
            "recordedRounds": [
                {
                    "round": 1,
                    "kind": "memory",
                    "verdict": "pass",
                    "memoryTree": "a" * 40,
                    "verdictRef": "v.md",
                    "findingsRemain": False,
                }
            ],
        }
        _write_json(leaf_json, leaf_data)
        with case.assertRaises(_Refused):
            mpass.verify_memory_pass_round(
                config,
                StartingAgent(agent_id="rev-pending", role="reviewer", subject="261210-DM-L1"),
                {**drift_rec, "status": "completed", "pipelineOutcome": {"memoryTree": "a" * 40}},
            )


def _check_group5_lease_and_build_id(case: unittest.TestCase) -> None:
    with case.subTest("group5_lease_and_build_id"), tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _config, contract, task_dir, _env = _setup_temp_env(root)
        assert contract.memory_worktree is not None

        # Same writer lease path regardless of cwd.
        p1 = curation_lease_path(contract.coordination_root, contract.memory_worktree)
        orig_cwd = os.getcwd()
        try:
            os.chdir(root)
            p2 = curation_lease_path(contract.coordination_root, contract.memory_worktree)
        finally:
            os.chdir(orig_cwd)
        case.assertEqual(p1, p2)

        # Build-identity mismatch refused BEFORE sending release byte b'G'.
        rec_p = task_dir / "notes" / "reports" / "role-executions" / "curator-build.json"
        rec_p.parent.mkdir(parents=True, exist_ok=True)
        rec_p.write_text("{}", encoding="utf-8")
        self_id = pctrl.read_process_identity(os.getpid())
        assert self_id is not None
        wrong_build = {
            **self_id,
            "buildIdentity": {"packageRoot": "/other/build", "version": "0.0"},
        }

        class _MismatchPopen:
            def __init__(self, cmd: list[str], **_kw: Any) -> None:
                id_fd = int(cmd[cmd.index("--id-fd") + 1])
                os.write(id_fd, (json.dumps(wrong_build) + "\n").encode())

            def wait(self, timeout: float | None = None) -> int:
                _ = timeout
                return 0

            def poll(self) -> int:
                return 0

        published: list[Any] = []
        with (
            patch("agents_remember.cli.pipeline.process_control.subprocess.Popen", _MismatchPopen),
            case.assertRaises(_PipelineExecutionError),
        ):
            pctrl.spawn_pipeline_execution(rec_p, publish_identity=published.append)
        case.assertEqual(published, [])


def _check_group5_starting_and_fences(case: unittest.TestCase) -> None:
    with case.subTest("group5_starting_and_fences"), tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, contract, _task_dir, _env = _setup_temp_env(root)
        self_id = pctrl.read_process_identity(os.getpid())
        assert self_id is not None

        # starting replay does NOT call _execute_prepared_launch; archive/retire treat starting without PID as unknown/owed.
        req_id = uuid.uuid4()
        _, start_rec = _make_pipeline_receipt(
            (config, contract, _task_dir),
            status="starting",
            requestId=str(req_id),
            requestDigest="dig-1",
            runnerStderrLog=(root / "runner.stderr.log").as_posix(),
            workspace={"path": contract.worktree_group.as_posix(), "lifecycleId": "lc-1"},
        )
        start_p = _leaf_rec_path(config)
        _write_json(start_p, start_rec)
        req_obj = RoleDispatchRequest.model_validate(
            {**_LEAF_SEL, "requestId": str(req_id), "action": "start"}
        )
        with patch(
            "agents_remember.cli.role_launch_liveness._execute_prepared_launch",
            side_effect=AssertionError("must not call _execute_prepared_launch for pipeline"),
        ):
            replay = _reconcile_prior_execution(config, start_p, req_obj, "dig-1")
            assert replay is not None
            case.assertEqual(json.loads(bytes(replay.body))["status"], "starting")

        # Archive on starting without pipelineProcess -> owed (never gone).
        arch = LeafAgentArchive(config).archive(contract, dry_run=False)
        case.assertEqual((len(arch["owed"]), len(arch["gone"])), (1, 0))

        # Retire on starting without pipelineProcess -> host-unreachable refusal.
        seat_stub = SimpleNamespace(
            receipt=start_rec,
            agent_id=start_rec["agentId"],
            path=start_p,
            answer=lambda ok, st, dt: {"ok": ok, "status": st, "detail": dt},
        )
        ret_ans = _retire_pipeline_seat(
            config,
            cast(Any, seat_stub),
            cast(Any, SimpleNamespace(role="manager", agent_id="mgr-1")),
            cast(Any, SimpleNamespace(interrupt_turn=True, reason="liveness check")),
        )
        case.assertEqual((ret_ans["ok"], ret_ans["status"]), (False, "host-unreachable"))

        # Closeout fence between reservation & PID publication + late completion after replacement.
        closing_rec = {
            **start_rec,
            "leafArchive": {"closing": True, "taskDocumentRef": _LEAF_SEL["taskDocumentRef"]},
        }
        _write_json(start_p, closing_rec)
        with patch(
            "agents_remember.cli.pipeline.process_control.spawn_pipeline_execution",
            side_effect=lambda _p, *, publish_identity, **_kw: publish_identity(self_id),
        ):
            spawn_res = pctrl.spawn_pipeline_worker(
                config,
                start_p,
                start_rec,
                pctrl.PipelineSpawnOptions(mode="initial", detail="start"),
            )
        case.assertFalse(spawn_res.ok)
        case.assertNotIn("pipelineProcess", _read_json(start_p))
        # Late completion does not overwrite a replacement receipt.
        replaced = {**start_rec, "requestId": str(uuid.uuid4()), "agentId": str(uuid.uuid4())}
        _write_json(start_p, replaced)
        case.assertIsNone(
            out._commit_terminal_receipt(
                start_p,
                start_rec,
                {"status": "completed", "stopReason": "completed", "detail": "x"},
                root / "r.md",
            )
        )
        case.assertEqual(_read_json(start_p)["requestId"], replaced["requestId"])

        # Dead running receipt includes runnerStderrLog path in failure detail.
        dead_rec = {
            **start_rec,
            "status": "running",
            "pipelineProcess": {"pid": 999999, "startTicks": 1, "bootId": "dead"},
        }
        _write_json(start_p, dead_rec)
        settled = wl.reconcile_running_pipeline_receipt(start_p, dead_rec)
        case.assertIn("runner.stderr.log", settled["detail"])


def _check_group6_cloud_debt(case: unittest.TestCase) -> None:
    with (
        case.subTest("group6_cloud_precreate_timeout_clears_debt"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, _, _, _ = _setup_temp_env(root)
        events: list[tuple[str, str]] = []
        backend = _cloud_backend(
            config,
            _StubCloudHost(),
            root / "cloud-scratch",
            lambda ev, sid: events.append((ev, sid)),
        )
        outcome = backend.complete_json(
            LLMCallRequest("pre1", "stage1", "s1", "sys", "usr", max_tokens=128)
        )
        case.assertFalse(outcome.ok)
        case.assertEqual((backend.owed_seat_ids, backend.uncertain_seat_ids), ((), ()))
        case.assertEqual([ev for ev, _ in events], ["minted", "archived"])


def _check_group7_settings_and_options(case: unittest.TestCase) -> None:
    with (
        case.subTest("group7_per_level_hijack_and_options_refusal"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, _, _, env = _setup_temp_env(root)
        oai_base = {
            "kind": "openai_compatible",
            "baseUrl": "http://127.0.0.1:1/v1",
            "model": "qwen",
            "maxTokens": 4096,
        }
        _write_json(
            Path(env["XDG_CONFIG_HOME"]) / "agents-remember" / "settings.json",
            {
                "orchestration": {
                    "rolesPerLevel": {"leaf": {"curator": {"harness": CURATOR_PIPELINE_HARNESS}}},
                    "curatorPipeline": {
                        "defaultProfile": "LocalQwen",
                        "profiles": {
                            "LocalQwen": {**oai_base, "maxContext": 32768},
                            "BadBudget": {**oai_base, "maxContext": 100},
                        },
                    },
                }
            },
        )
        _write_json(
            agentic_settings_path(config.repositories["demo-repo"].path),
            {"orchestration": {"roles": {"curator": {"model": "CloudClaude"}}}},
        )
        with patch.dict(os.environ, env):
            loaded = load_agentic_settings(
                config.coordination_root, repo_root=config.repositories["demo-repo"].path
            )
            knobs = loaded.resolved_role_knobs("curator", "leaf")
            case.assertEqual(
                (knobs.harness, knobs.model, knobs.extra_args), (CURATOR_PIPELINE_HARNESS, None, {})
            )
            req = RoleDispatchRequest.model_validate(
                {**_LEAF_SEL, "requestId": str(uuid.uuid4()), "action": "start"}
            )
            case.assertTrue(opts.request_targets_pipeline(config, req))
            rd_prior: dict[str, Any] = {"available": False, "refusal": "prior error"}
            dec = opts.EffectiveCuratorDecision
            opts._apply_curator_defaults_override(
                config,
                loaded,
                dec(
                    {"agent": CURATOR_PIPELINE_HARNESS, "model": "LocalQwen"},
                    CURATOR_PIPELINE_HARNESS,
                    True,
                ),
                rd_prior,
                "/u.json",
            )
            case.assertEqual((rd_prior["available"], rd_prior["refusal"]), (False, "prior error"))
            rd_budget: dict[str, Any] = {}
            opts._apply_curator_defaults_override(
                config,
                loaded,
                dec(
                    {"agent": CURATOR_PIPELINE_HARNESS, "model": "BadBudget"},
                    CURATOR_PIPELINE_HARNESS,
                    True,
                ),
                rd_budget,
                "/u.json",
            )
            case.assertFalse(rd_budget["available"])
            pipe_opt = opts.build_curator_pipeline_agent_option(loaded, paseo_available=False)
            outage = opts._paseo_down_options_fallback(
                loaded,
                dec({"agent": "claude", "model": "claude-sonnet-4-5"}, "claude", False),
                pipe_opt,
                "/u.json",
                "down",
            )
            assert outage is not None
            case.assertEqual(
                (outage["roleDefaults"]["agent"], outage["roleDefaults"]["available"]),
                ("claude", False),
            )


def _check_authority_and_stdio(case: unittest.TestCase) -> None:
    with case.subTest("authority_stdio_and_live_memory_tree"), tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, contract, _task_dir, _env = _setup_temp_env(root)
        dups: list[tuple[int, int]] = []
        with (
            patch(f"{_CE}.os.open", side_effect=[10, 11, 12]),
            patch(f"{_CE}.os.dup2", side_effect=lambda src, dst: dups.append((src, dst))),
            patch(f"{_CE}.os.close"),
        ):
            ce._redirect_stdio(root / "logs" / "runner.stderr.log")
            ce._redirect_stdio(None)
        case.assertTrue((11, 2) in dups and (12, 2) in dups)
        case.assertIsNone(mpass.live_memory_tree_for_receipt({}))
        case.assertIsNone(
            mpass.live_memory_tree_for_receipt({"pipelineLaunchSpec": {"contractPath": "/no/such"}})
        )
        case.assertIsNotNone(
            mpass.live_memory_tree_for_receipt(
                {"pipelineLaunchSpec": {"contractPath": contract.contract_path.as_posix()}}
            )
        )
        rec_p = config.coordination_root / "tasks" / "r.json"
        base_spec = {
            "coordinationRoot": config.coordination_root.as_posix(),
            "worktreeGroup": contract.worktree_group.as_posix(),
            "repoId": contract.repo_name,
            "leafId": contract.leaf_id or "",
        }
        ce._verify_execution_authority(rec_p, {"pipelineLaunchSpec": base_spec}, config, contract)
        for bad_spec, bad_rec_p in (
            ({**base_spec, "coordinationRoot": (root / "other").as_posix()}, rec_p),
            (base_spec, root / "outside-receipt.json"),
            ({**base_spec, "worktreeGroup": (root / "other-wt").as_posix()}, rec_p),
            ({**base_spec, "repoId": "wrong-repo"}, rec_p),
        ):
            with case.assertRaises(_PipelineExecutionError):
                ce._verify_execution_authority(
                    bad_rec_p, {"pipelineLaunchSpec": bad_spec}, config, contract
                )
        with case.assertRaises(_PipelineExecutionError):
            ce._verify_execution_authority(
                rec_p,
                {
                    "pipelineLaunchSpec": base_spec,
                    "intakeMode": _INTAKE_CHECKED,
                    "intakeEvidence": {"candidateIdentity": "stale-tree-id"},
                },
                config,
                contract,
            )


def _check_termination_and_reconcile_status(case: unittest.TestCase) -> None:
    with (
        case.subTest("sigterm_orchestrator_and_finalize_reconcile"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, _task_dir, _env = _setup_temp_env(root)
        fake_cfg = SimpleNamespace(
            out_dir=root / "orch-out",
            code_root=contract.code_worktree,
            memory_root=contract.memory_worktree,
            repo_id=contract.repo_name,
            contract_path=contract.contract_path,
            config_path=config.config_path,
            max_items_per_batch=4,
            max_repair_rounds=1,
            dry_run=False,
        )
        fake_backend = SimpleNamespace(
            profile_name="LocalQwen",
            kind="openai_compatible",
            prompt_budget=lambda: 16000,
            provenance_metadata=lambda: {"profile": "LocalQwen"},
            close=lambda: None,
        )
        orch = "agents_remember.application.curation_pipeline.orchestrator"
        with (
            patch(f"{orch}.InProcessARBridge"),
            patch(
                f"{orch}._execute_stages", side_effect=TerminationRequested("sigterm during stage")
            ),
            case.assertRaises(TerminationRequested) as cm,
        ):
            run_curation_pipeline(fake_cfg, backend=fake_backend)  # type: ignore[arg-type]
        assert cm.exception.run_result is not None
        case.assertEqual(
            (cm.exception.run_result.evidence_flushed, cm.exception.run_result.computation_ok),
            (False, False),
        )
        flush_fail = CurationRunResult(
            True,
            "completed",
            "closed",
            "r1",
            computation_ok=True,
            evidence_flushed=False,
            inner_seats_archived=True,
        )
        _reconcile_finalize_status(flush_fail, ())
        case.assertEqual(flush_fail.stop_reason, "evidence_flush_failed")
        owed_fail = CurationRunResult(
            True,
            "completed",
            "closed",
            "r2",
            computation_ok=True,
            evidence_flushed=True,
            inner_seats_archived=False,
        )
        _reconcile_finalize_status(owed_fail, ("seat-owed",))
        case.assertEqual(owed_fail.stop_reason, "inner_seat_archive_owed")


def _check_verdict_and_drift_guards(case: unittest.TestCase) -> None:
    with case.subTest("verdict_and_drift_guards"), tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, contract, task_dir, _env = _setup_temp_env(root)
        bad_route = RouteReviewRecord(
            candidateTree="a" * 40,
            verdict="block",
            verdictRef="role-reports/reviewer/r1.md",
            reviewedAt="2026-12-20T00:00:00Z",
            routes=[RouteReviewUnit(route="main", verdict="block", evidenceRef="ev.md")],
        )
        with case.assertRaises(_PipelineIntakeError):
            intake._validate_review_state_pass(_code_state("pass"), route_review=bad_route)
        with case.assertRaises(_PipelineIntakeError):
            intake._verify_reviewer_trigger_messages(
                [{"senderAgentId": "mgr-1", "senderRole": "manager", "text": "code-r1.md start"}],
                reviewer_id="rev-1",
                verdict_ref="role-reports/reviewer/code-r1.md",
            )
        with case.assertRaises(_Refused):
            mpass.verify_memory_tree_match(
                {"pipelineOutcome": {"memoryTree": "a" * 40}, "pipelineLaunchSpec": {}},
                ReviewRound(round=1, kind="memory", findingsRemain=False, memoryTree="a" * 40),
                "cur-1",
            )
        _assert_detached_code_lane_recheck(case, config, contract, task_dir, bad_route)
        for bad_prof in (
            CuratorProfileSettings(
                kind="openai_compatible", base_url="http://evil:9/v1", model="q"
            ),
            CuratorProfileSettings(
                kind="openai_compatible", base_url="http://127.0.0.1:9999/v1", model="other"
            ),
        ):
            with case.assertRaises(_PipelineExecutionError):
                ce._verify_profile_identity(
                    "LocalQwen",
                    bad_prof,
                    {
                        "profileKind": "openai_compatible",
                        "profileTarget": "http://127.0.0.1:9999/v1",
                        "profileModel": "q",
                    },
                )


def _assert_detached_code_lane_recheck(
    case: unittest.TestCase,
    config: Any,
    contract: Any,
    task_dir: Path,
    bad_route: RouteReviewRecord,
) -> None:
    from agents_remember.application.task_docs.task_doc_route_review import (  # noqa: PLC0415
        candidate_identity_for_review,
    )

    code_id = candidate_identity_for_review(config, contract, "demo-repo", {"reviewKind": "code"})
    assert code_id is not None
    leaf_p = task_dir / "01_leaf.json"
    base_doc = TaskDocument.model_validate(_read_json(leaf_p))
    rec_path = config.coordination_root / "tasks" / "ok.json"
    checked_rec = {
        "intakeMode": _INTAKE_CHECKED,
        "intakeEvidence": {"candidateIdentity": code_id},
        "selection": _LEAF_SEL,
        "pipelineLaunchSpec": {
            "coordinationRoot": config.coordination_root.as_posix(),
            "worktreeGroup": contract.worktree_group.as_posix(),
            "repoId": "demo-repo",
            "leafId": "261210-DM-L1",
        },
    }

    def _write_doc(doc: TaskDocument) -> None:
        _write_json(leaf_p, doc.model_dump(mode="json", exclude_none=True))

    def _rec_review(doc: TaskDocument, **kw: Any) -> TaskDocument:
        return record_task_review(
            doc, {"candidateTree": "a" * 40, "verdictRef": "r1.md", **kw}, actual_candidate=code_id
        )

    # Absent verdict + absent producerChecksConfirmed is refused before Stage 0.
    legacy = base_doc.model_copy(
        update={
            "reviewState": ReviewState(
                round=1,
                pending=False,
                candidateIdentity=code_id,
                remainingFindingIds=[],
                recordedRounds=[
                    ReviewRound(round=1, kind="code", findingsRemain=False, verdictRef="v.md")
                ],
            )
        }
    )
    passed = _rec_review(
        begin_task_review(base_doc), verdict="pass", producerChecksConfirmed=True, findings=[]
    )
    withdrawn = _rec_review(
        passed, verdict="pass", producerChecksConfirmed=False, remainingFindingIds=[]
    )
    zero_block = _rec_review(begin_task_review(base_doc), verdict="block", findings=[])
    blocked = _rec_review(
        begin_task_review(base_doc),
        verdict="block",
        findings=[{"findingId": "C-1", "description": "report error"}],
    )
    corrected = _rec_review(
        blocked, verdict="pass", producerChecksConfirmed=True, remainingFindingIds=[]
    )
    assert corrected.reviewState is not None
    case.assertTrue(corrected.reviewState.recordedRounds[-1].findingsRemain)
    case.assertEqual(corrected.reviewState.remainingFindingIds, [])
    for ok_doc in (passed, corrected):
        _write_doc(ok_doc)
        ce._verify_execution_authority(rec_path, checked_rec, config, contract)
    for bad_doc in (
        legacy,
        withdrawn,
        zero_block,
        corrected.model_copy(update={"routeReview": bad_route}),
        begin_task_review(corrected),
    ):
        _write_doc(bad_doc)
        with case.assertRaises(_PipelineIntakeError):
            ce._verify_execution_authority(rec_path, checked_rec, config, contract)


def _check_liveness_and_settings_guards(case: unittest.TestCase) -> None:
    with case.subTest("liveness_and_settings_guards"), tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, contract, task_dir, env = _setup_temp_env(root)
        rec_p = _leaf_rec_path(config)
        _, post_commit = _make_pipeline_receipt(
            (config, contract, task_dir),
            status="completed",
            requestDigest="d-post",
            pipelineProcess=pctrl.read_process_identity(os.getpid()),
            baselineMemoryTree="abc123def456" + "0" * 28,
            runnerStderrLog=(root / "runner.stderr.log").as_posix(),
        )
        _write_json(rec_p, post_commit)
        case.assertEqual(pctrl.pipeline_process_liveness(post_commit), "alive")
        replace_busy = wl.teardown_pipeline_seat(
            config,
            rec_p,
            post_commit,
            wl.PipelineTeardownOptions(
                reason="replace",
                interrupt_turn=False,
                intent=Retirement("manager agent mgr-1", "mgr-1", "replace", "replace"),
            ),
        )
        case.assertEqual(
            (replace_busy.ok, replace_busy.status, replace_busy.held_cleared),
            (False, "agent-in-turn", False),
        )
        case.assertNotIn("retireIntent", _read_json(rec_p))
        seat_stub = SimpleNamespace(
            receipt=post_commit,
            agent_id=post_commit["agentId"],
            path=rec_p,
            answer=lambda ok, st, dt: {"ok": ok, "status": st, "detail": dt},
        )
        ret_busy = _retire_pipeline_seat(
            config,
            cast(Any, seat_stub),
            cast(Any, SimpleNamespace(role="manager", agent_id="mgr-1")),
            cast(Any, SimpleNamespace(interrupt_turn=False, reason="post-commit check")),
        )
        case.assertEqual(ret_busy["status"], "agent-in-turn")
        case.assertNotIn("retireIntent", _read_json(rec_p))

        # Stranded starting receipt (>60s old, no pipelineProcess) reconciles to failed/spawn_abandoned.
        stranded = {**post_commit, "status": "starting", "updatedAt": "2020-01-01T00:00:00Z"}
        stranded.pop("pipelineProcess", None)
        _write_json(rec_p, stranded)
        settled_start = wl.reconcile_running_pipeline_receipt(rec_p, stranded)
        case.assertEqual(
            (settled_start["status"], settled_start["stopReason"]), ("failed", "spawn_abandoned")
        )

        # baselineMemoryTree recovery note on dead running receipt.
        dead_run = {
            **post_commit,
            "status": "running",
            "pipelineProcess": {"pid": 999999, "startTicks": 1, "bootId": "dead"},
        }
        _write_json(rec_p, dead_run)
        settled_dead = wl.reconcile_running_pipeline_receipt(rec_p, dead_run)
        case.assertIn("abc123def456", settled_dead["detail"])
        case.assertIn("replacesAgentId=", settled_dead["detail"])

        # Flat roles.curator model preserved when rolesPerLevel omits model.
        u_settings = Path(env["XDG_CONFIG_HOME"]) / "agents-remember" / "settings.json"
        u_doc = _read_json(u_settings)
        u_doc["orchestration"]["curatorPipeline"]["defaultProfile"] = "CloudClaude"
        u_doc["orchestration"]["roles"]["curator"] = {
            "harness": CURATOR_PIPELINE_HARNESS,
            "model": "LocalQwen",
        }
        u_doc["orchestration"]["rolesPerLevel"] = {
            "leaf": {"curator": {"harness": CURATOR_PIPELINE_HARNESS}}
        }
        _write_json(u_settings, u_doc)
        with patch.dict(os.environ, env):
            loaded = load_agentic_settings(config.coordination_root, contract.code_worktree)
            knobs = loaded.resolved_role_knobs("curator", "leaf")
            case.assertEqual((knobs.harness, knobs.model), (CURATOR_PIPELINE_HARNESS, "LocalQwen"))


def _check_positive_delivery_and_return_routing(case: unittest.TestCase) -> None:
    """Fast zero-LLM positive Curator-to-Reviewer delivery + role-plus-leaf return routing proof."""
    with (
        case.subTest("fast_zero_llm_positive_delivery_and_return_routing"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, task_dir, _env = _setup_temp_env(root)
        rev_sel, rev_id, ws = (
            {**_LEAF_SEL, "role": "reviewer"},
            str(uuid.uuid4()),
            {"path": contract.worktree_group.as_posix()},
        )
        _write_json(
            _receipt_path(config, RoleSelection.model_validate(rev_sel)),
            dict(
                schema=RECEIPT_SCHEMA,
                requestId=str(uuid.uuid4()),
                requestDigest="rev-d",
                role="reviewer",
                agentId=rev_id,
                status="running",
                workspace=ws,
                selection=rev_sel,
                execution={"kind": "paseo-agent", "agentId": rev_id},
            ),
        )
        cur_req, cur_id = str(uuid.uuid4()), str(uuid.uuid4())
        rep_p, cur_rec = _make_pipeline_receipt(
            (config, contract, task_dir),
            requestId=cur_req,
            agentId=cur_id,
            intake_mode=_INTAKE_CHECKED,
            requestDigest="cur-d",
            workspace=ws,
        )
        rec_p = _leaf_rec_path(config)
        _write_json(rec_p, cur_rec)
        sent: list[tuple[str, str]] = []

        class _ReachableHost(PaseoHost):
            def require_host(self, _cfg: Any) -> HostRuntime:
                return HostRuntime(root / "paseo", "127.0.0.1:9786")

            def read_seat(self, _cfg: Any, _aid: str) -> AgentReading:
                return AgentReading(reachable=True, found=True, archived=False, lifecycle="idle")

            def seat_in_turn(self, _cfg: Any, _aid: str) -> bool:
                return False

            def send_message(self, _cfg: Any, send: Any) -> MessageDelivery:
                sent.append((str(send.agent_id), str(send.text)))
                return MessageDelivery(readable=True, delivered=True, taken="started")

        outcome = dict(
            status="completed",
            stopReason="completed",
            detail="Guided curation completed.",
            computationOk=True,
            evidenceFlushed=True,
            innerSeatsArchived=True,
            handoffDelivered=False,
            codeTree="a" * 40,
            memoryTree="b" * 40,
            pendingDelivery=None,
        )
        bind_host_port(_ReachableHost)  # type: ignore[arg-type]
        try:
            rc = out._commit_and_deliver(
                out._CommitTarget(rec_p, cur_rec, config, rep_p, root / "round-1"),
                outcome,
                overall_ok=True,
            )
        finally:
            bind_host_port(PaseoHost)
        final_rec = _read_json(rec_p)
        po = final_rec["pipelineOutcome"]
        case.assertEqual(
            (
                rc,
                po["handoffDelivered"],
                po["deliveryState"],
                final_rec.get("pendingDelivery"),
                [a for a, _ in sent],
            ),
            (0, True, "delivered", None, [rev_id]),
        )
        with patch(
            "agents_remember.cli.role_message_delivery.host_port",
            side_effect=AssertionError("must not call host_port"),
        ):
            case.assertEqual(_candidate_state(config, final_rec), ("live", cur_id))


def _seat_debt(rec: Mapping[str, Any]) -> tuple[list[str], list[str], bool]:
    return (
        store.pipeline_inner_seat_ids(rec),
        store.pipeline_uncertain_seat_ids(rec),
        bool(rec.get("leafArchive", {}).get("closing")),
    )


def _check_close_boundary_inner_seats(case: unittest.TestCase) -> None:
    """Prove both sides of leaf-close boundary for inner Cloud seat accounting."""
    eq = case.assertEqual
    req = LLMCallRequest("cb1", "stage1", "s1", "sys", "usr", max_tokens=128)
    with (
        case.subTest("close_boundary_post_close_mint_aborts_before_run_launch"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, task_dir, _ = _setup_temp_env(root)
        _, rec = _make_pipeline_receipt((config, contract, task_dir), status="running")
        rec_p = _leaf_rec_path(config)
        case.assertTrue(
            store.PipelineSeatStore.create_new(rec_p, rec) and _mark_closing(rec_p, rec)
        )
        launch_calls: list[bool] = []

        def _never_launch() -> LaunchOutcome:
            launch_calls.append(True)
            raise AssertionError("host.run_launch must not run after refused minted event")

        host = _StubCloudHost(
            on_launch=_never_launch,
            archive_reply=SeatArchiveReply("unused", False, False, False, None, ""),
        )
        backend = _cloud_backend(
            config, host, root / "cloud-a", ce._make_inner_seat_callback(rec_p, rec)
        )
        with case.assertRaises(TerminationRequested):
            backend.complete_json(req)
        stored = store.PipelineSeatStore.read_locked(rec_p)
        assert stored is not None
        eq((launch_calls, *_seat_debt(stored)), ([], [], [], True))

    with (
        case.subTest("close_boundary_pre_close_mint_cleanup_accounted_through_close_and_archive"),
        tempfile.TemporaryDirectory() as tmp,
    ):
        root = Path(tmp)
        config, contract, task_dir, _ = _setup_temp_env(root)
        _, rec = _make_pipeline_receipt(
            (config, contract, task_dir),
            status="running",
            pipelineProcess={"pid": 999999, "startTicks": 1, "bootId": "dead"},
            workspace={"path": contract.worktree_group.as_posix(), "lifecycleId": "lc-1"},
        )
        rec_p = _leaf_rec_path(config)
        case.assertTrue(store.PipelineSeatStore.create_new(rec_p, rec))
        minted: list[str] = []

        def _close_on_precreate() -> LaunchOutcome:
            snap = store.PipelineSeatStore.read_locked(rec_p)
            assert snap is not None
            eq(_seat_debt(snap)[:2], (minted, minted))
            case.assertTrue(_mark_closing(rec_p, rec))
            return LaunchOutcome(kind="no-answer", code="timeout", message="leaf closing")

        host = _StubCloudHost(
            on_build=lambda lnch: minted.append(str(lnch.agent_id)), on_launch=_close_on_precreate
        )
        backend = _cloud_backend(
            config, host, root / "cloud-b", ce._make_inner_seat_callback(rec_p, rec)
        )
        case.assertFalse(backend.complete_json(req).ok)
        after = store.PipelineSeatStore.read_locked(rec_p)
        assert after is not None
        eq(_seat_debt(after), ([], [], True))
        unc = store.record_pipeline_inner_seat_event(
            rec_p, "uncertain", minted[0], expected_receipt=rec
        )
        cleared = store.record_pipeline_inner_seat_event(
            rec_p, "archived", minted[0], expected_receipt=rec
        )
        assert unc is not None and cleared is not None
        eq((_seat_debt(unc)[1:], _seat_debt(cleared)), ((minted, True), ([], [], True)))
        eq(LeafAgentArchive(config).archive(contract, dry_run=False)["owed"], [])


def run_pipeline_durability_regressions(case: unittest.TestCase) -> None:
    """Execute guided curation pipeline intake, durability, liveness, and routing subtests."""
    _check_group1_verdicts_and_intake(case)
    _check_group2_binding_delivery_and_routing(case)
    _check_group3_4_drift_and_sigterm(case)
    _check_group5_lease_and_build_id(case)
    _check_group5_starting_and_fences(case)
    _check_group6_cloud_debt(case)
    _check_group7_settings_and_options(case)
    _check_close_boundary_inner_seats(case)
    _check_authority_and_stdio(case)
    _check_termination_and_reconcile_status(case)
    _check_verdict_and_drift_guards(case)
    _check_liveness_and_settings_guards(case)
    _check_positive_delivery_and_return_routing(case)
