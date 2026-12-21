"""Deterministic tests for guided-curation-pipeline Curator routing, authority, and lifecycle."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from agents_remember.application.curation_pipeline.backends.host_seat import (
    HostSeatBackend,
    HostSeatOptions,
)
from agents_remember.application.curation_pipeline.backends.preflight import (
    pinned_paseo_version,
    resolve_profile_name,
    run_profile_preflight,
)
from agents_remember.application.curation_pipeline.lease import (
    RETIRE_SIGTERM_GRACE_SECONDS,
    TerminationRequested,
    acquire_curation_writer_lease,
    curation_lease_path,
    defer_sigterm_during_commit,
    sigterm_guard,
)
from agents_remember.application.curation_pipeline.orchestrator import CurationRunResult
from agents_remember.application.task_docs.task_doc_route_review import (
    candidate_identity_for_review,
)
from agents_remember.cli.curate import add_arguments as add_curate_arguments
from agents_remember.cli.curate import run as run_curate_command
from agents_remember.cli.paseo_catalog import (
    LauncherCatalog,
    LaunchSelectionRefused,
    resolve_agent_selection,
)
from agents_remember.cli.pipeline.curate_execution import execute_pipeline_receipt
from agents_remember.cli.pipeline.delivery_handoff import deliver_candidate_to_reviewer
from agents_remember.cli.pipeline.intake import (
    INTAKE_STANDALONE_DASHBOARD,
    IntakeCheckContext,
    PipelineIntakeError,
    handle_pipeline_role_message,
    preflight_held_pipeline_intake,
    verify_code_pass_evidence,
)
from agents_remember.cli.pipeline.options import (
    build_curator_pipeline_agent_option,
    enrich_curator_launcher_options,
    pipeline_model_options_payload,
    resolve_effective_curator_decision,
    resolve_pipeline_choice,
)
from agents_remember.cli.pipeline.process_control import (
    check_process_liveness,
    read_process_identity,
    stop_pipeline_process,
)
from agents_remember.cli.pipeline.seat_store import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    record_pipeline_inner_seat_event,
)
from agents_remember.cli.pipeline.worker_lifecycle import (
    PipelineTeardownOptions,
    reconcile_pipeline_leaf_occupancy,
    reconcile_running_pipeline_receipt,
    settle_pipeline_inner_seats,
    teardown_pipeline_seat,
)
from agents_remember.cli.role_deferred_held import apply_leaf_holder
from agents_remember.cli.role_launch_archive import LeafAgentArchive
from agents_remember.cli.role_launch_liveness import _Replacement
from agents_remember.cli.role_launch_receipts import _public_execution, _receipt_path
from agents_remember.cli.role_message_delivery import _Refused
from agents_remember.cli.role_retirement_receipt import Retirement
from agents_remember.cli.role_start_answer import started_answer
from agents_remember.errors import CurationBackendError
from agents_remember.kernel.agentic_settings import (
    CURATOR_PIPELINE_HARNESS,
    AgenticSettingsError,
    agentic_settings_path,
    load_agentic_settings,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.models.curation_pipeline import HostSeatProfileConfig, LLMCallRequest
from agents_remember.models.host.port import SeatArchiveReply
from agents_remember.models.role_agents import RoleMessageCall
from agents_remember.models.role_launch import LaunchOutcome
from agents_remember.models.role_launcher import RoleAgentOverride, RoleDispatchRequest
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.document import TaskDocument
from agents_remember.tasks.store import write_task_doc
from agents_remember.worktrees.modules.git import worktree_candidate_tree
from agents_remember.worktrees.worktree_contract import (
    ContractTask,
    LeafIdentity,
    RepoBranchPlan,
    WorktreeContract,
    default_contract,
    write_contract,
)
from curator_pipeline_audit_support import run_pipeline_durability_regressions
from curator_pipeline_lifecycle_support import run_pipeline_lifecycle_regressions
from curator_pipeline_routing_support import (
    run_dispatch_and_intake_branches,
    run_execute_failure_branches,
    run_preflight_probe_branches,
    run_spawn_and_daemon_branches,
)
from fastapi import HTTPException


def _init_git_repo(path: Path, initial_file: str = "README.md", content: str = "init\n") -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / initial_file).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", initial_file], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)


def _sample_pipeline_settings_dict() -> dict[str, Any]:
    return {
        "orchestration": {
            "roles": {
                "curator": {
                    "harness": CURATOR_PIPELINE_HARNESS,
                    "model": "LocalQwen",
                    "stepUp": {"harness": "claude", "model": "claude-opus-4-6"},
                }
            },
            "curatorPipeline": {
                "defaultProfile": "LocalQwen",
                "profiles": {
                    "LocalQwen": {
                        "kind": "openai_compatible",
                        "baseUrl": "http://127.0.0.1:8080/v1",
                        "model": "qwen3-32b",
                        "maxContext": 32768,
                        "maxTokens": 4096,
                    },
                    "CloudClaude": {
                        "kind": "host_seat",
                        "harness": "claude",
                        "model": "claude-sonnet-4-6",
                        "maxContext": 200000,
                        "maxTokens": 8192,
                    },
                    "CloudCodex": {
                        "kind": "host_seat",
                        "harness": "codex",
                        "model": "gpt-5.4",
                        "maxContext": 200000,
                        "maxTokens": 8192,
                    },
                },
            },
        }
    }


def _write_user_settings(root: Path, payload: dict[str, Any]) -> tuple[Path, dict[str, str]]:
    xdg = root / "xdg"
    user_file = xdg / "agents-remember" / "settings.json"
    user_file.parent.mkdir(parents=True, exist_ok=True)
    user_file.write_text(json.dumps(payload), encoding="utf-8")
    return user_file, {"XDG_CONFIG_HOME": xdg.as_posix()}


def _make_runtime_config(root: Path, repo_root: Path) -> McpRuntimeConfig:
    coord, mem_main, cfg_path = root / "coordination", root / "memory-main", root / "ar-config.json"
    coord.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "workspaceRoot": root.as_posix(),
                "coordinationRoot": coord.as_posix(),
                "transcriptRoot": (root / "transcripts").as_posix(),
                "repositories": [
                    {
                        "repoId": "demo-repo",
                        "path": repo_root.as_posix(),
                        "memoryRoot": mem_main.as_posix(),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return McpRuntimeConfig(
        config_path=cfg_path,
        workspace_root=root,
        coordination_root=coord,
        transcript_root=root / "transcripts",
        repositories={
            "demo-repo": RepositoryScope(repo_id="demo-repo", path=repo_root, memory_root=mem_main)
        },
    )


def _git_head(path: Path) -> str:
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()


def _tree_sha(root: Path) -> str:
    with tempfile.NamedTemporaryFile(prefix="ar-idx-", delete=False) as handle:
        idx = Path(handle.name)
    idx.unlink(missing_ok=True)
    try:
        return worktree_candidate_tree(root, idx)
    finally:
        idx.unlink(missing_ok=True)


def _make_leaf_fixture(
    root: Path,
) -> tuple[McpRuntimeConfig, TaskDocumentRef, WorktreeContract, Path]:
    repo_root, mem_repo_root = root / "demo-repo", root / "memory-main"
    _init_git_repo(repo_root)
    _init_git_repo(mem_repo_root, "INDEX.md", "# Index\n")
    config = _make_runtime_config(root, repo_root)
    task_dir = config.coordination_root / "tasks" / "demo-repo" / "261210_demo"
    task_dir.mkdir(parents=True, exist_ok=True)
    ts = "2026-12-12T00:00:00Z"
    write_task_doc(
        task_dir,
        TaskDocument(
            id="261210-DM",
            kind="master",
            repo="demo-repo",
            slug="master",
            title="Demo Master",
            createdAt=ts,
        ),
    )
    write_task_doc(
        task_dir,
        TaskDocument(
            id="261210-DM-L1",
            kind="subTask",
            repo="demo-repo",
            slug="01_leaf",
            title="Demo Leaf",
            master="261210-DM",
            createdAt=ts,
        ),
    )
    contract = default_contract(
        ContractTask(
            coordination_root=config.coordination_root,
            repo_name="demo-repo",
            name="261210_demo",
            workflow_kind="light-task",
            memory_mode="external",
        ),
        leaf=LeafIdentity(worktree_name="01_leaf", leaf_id="261210-DM-L1", lifecycle_id="lc-1"),
        code=RepoBranchPlan(
            repo_path=repo_root,
            source_branch="main",
            work_branch="ar/01_leaf",
            base_commit=_git_head(repo_root),
        ),
        memory=RepoBranchPlan(
            repo_path=mem_repo_root,
            source_branch="main",
            work_branch="ar/memory-01_leaf",
            base_commit=_git_head(mem_repo_root),
        ),
    )
    _init_git_repo(contract.code_worktree, "src.py", "x = 1\n")
    assert contract.memory_worktree is not None
    _init_git_repo(contract.memory_worktree, "INDEX.md", "# Index\n")
    contract.contract_path.parent.mkdir(parents=True, exist_ok=True)
    write_contract(contract.contract_path, contract)
    return (
        config,
        TaskDocumentRef(repository="demo-repo", path="261210_demo/01_leaf.json"),
        contract,
        task_dir,
    )


class CuratorPipelineRoutingTests(unittest.TestCase):
    def test_settings_authority_and_override_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_root = root / "repo"
            repo_file = agentic_settings_path(repo_root)
            repo_file.parent.mkdir(parents=True, exist_ok=True)
            coord = root / "coordination"
            coord.mkdir(parents=True, exist_ok=True)

            with self.subTest("user-layer curator-pipeline admitted and repo hijack blocked"):
                user_file, env = _write_user_settings(root, _sample_pipeline_settings_dict())
                repo_file.write_text(
                    json.dumps(
                        {
                            "orchestration": {
                                "roles": {"curator": {"harness": "claude", "model": "opus"}}
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                with patch.dict(os.environ, env):
                    loaded = load_agentic_settings(coord, repo_root=repo_root)
                self.assertEqual(loaded.roles["curator"].harness, CURATOR_PIPELINE_HARNESS)
                self.assertEqual(loaded.roles["curator"].model, "LocalQwen")
                self.assertEqual(
                    loaded.roles["curator"].origins["harness"].source, user_file.as_posix()
                )

            with self.subTest("curator-pipeline refused on non-curator, stepUp, harnesses, repo"):
                for payload in (
                    {"orchestration": {"roles": {"worker": {"harness": CURATOR_PIPELINE_HARNESS}}}},
                    {
                        "orchestration": {
                            "stepUp": {"worker": {"tier1": {"harness": CURATOR_PIPELINE_HARNESS}}}
                        }
                    },
                    {"orchestration": {"harnesses": {CURATOR_PIPELINE_HARNESS: {}}}},
                ):
                    _user_file, env = _write_user_settings(root, payload)
                    with patch.dict(os.environ, env), self.assertRaises(AgenticSettingsError):
                        load_agentic_settings(coord)
                _user_file, env = _write_user_settings(root, {"orchestration": {}})
                repo_file.write_text(
                    json.dumps(
                        {
                            "orchestration": {
                                "roles": {"curator": {"harness": CURATOR_PIPELINE_HARNESS}}
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                with patch.dict(os.environ, env), self.assertRaises(AgenticSettingsError):
                    load_agentic_settings(coord, repo_root=repo_root)

            with self.subTest("exact profile ID match and override isolation"):
                _user_file, env = _write_user_settings(root, _sample_pipeline_settings_dict())
                config = _make_runtime_config(root, repo_root)
                with patch.dict(os.environ, env):
                    loaded = load_agentic_settings(coord)
                    self.assertEqual(
                        resolve_profile_name(loaded.curator_pipeline, "LocalQwen"), "LocalQwen"
                    )
                    with self.assertRaises(CurationBackendError):
                        resolve_profile_name(loaded.curator_pipeline, "localqwen")
                    with self.assertRaises(CurationBackendError):
                        resolve_profile_name(loaded.curator_pipeline, "Local Qwen")

                    # Pipeline selection clears Paseo-only knobs and isolates explicit overrides.
                    agent_id, opts = resolve_pipeline_choice(
                        config,
                        {
                            "role": "curator",
                            "agent": CURATOR_PIPELINE_HARNESS,
                            "model": "LocalQwen",
                        },
                        {"agentId": CURATOR_PIPELINE_HARNESS},
                    ) or ("", {})
                    self.assertEqual(agent_id, CURATOR_PIPELINE_HARNESS)
                    self.assertEqual(opts["model"], "LocalQwen")
                    self.assertIsNone(opts["effort"])
                    self.assertIsNone(opts["mode"])
                    self.assertEqual(opts["featureValues"], {})

                    # Switching to explicit Claude must NOT inherit LocalQwen as Claude model.
                    self._assert_override_isolation_and_step_up(config)

    def _assert_override_isolation_and_step_up(self, config: McpRuntimeConfig) -> None:
        fake_catalog = LauncherCatalog(
            agents=(
                {
                    "id": "claude",
                    "label": "Claude",
                    "models": [{"id": "claude-sonnet-4-6", "label": "Sonnet", "isDefault": True}],
                    "modes": [],
                },
            ),
            origin="paseo",
            asked=True,
            discovery={"source": "fresh"},
        )
        fake_host = type(
            "H",
            (),
            {
                "catalog_scope": lambda *_a, **_kw: "test-scope",
                "model_options": lambda *_a, **_kw: None,
            },
        )()
        defaults = {
            "role": "curator",
            "agent": CURATOR_PIPELINE_HARNESS,
            "model": "LocalQwen",
            "effort": None,
            "serviceTier": None,
            "mode": None,
            "featureValues": {},
            "choices": {},
        }
        with (
            patch("agents_remember.cli.paseo_catalog.host_port", return_value=fake_host),
            patch("agents_remember.cli.paseo_catalog.selected_model_features", return_value=None),
        ):
            resolved_agent, resolved_opts = resolve_agent_selection(
                config,
                defaults,
                ("claude",),
                RoleAgentOverride(agentId="claude"),
                catalog=fake_catalog,
            )
        self.assertEqual(resolved_agent, "claude")
        self.assertNotEqual(resolved_opts.get("model"), "LocalQwen")
        with self.assertRaises(LaunchSelectionRefused) as ctx:
            resolve_agent_selection(
                config,
                {"role": "curator", "agent": CURATOR_PIPELINE_HARNESS},
                ("claude",),
                RoleAgentOverride(agentId=CURATOR_PIPELINE_HARNESS, modelId="CloudCodex"),
                catalog=fake_catalog,
            )
        self.assertIn(pinned_paseo_version(), str(ctx.exception))
        step_ctx = type("Ctx", (), {"role": "curator", "effective_task": None})()
        self.assertFalse(
            resolve_effective_curator_decision(
                config, step_ctx, step_up="manual escalation"
            ).targets_pipeline
        )

    def test_curate_check_and_unified_writer_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _user_file, env = _write_user_settings(root, _sample_pipeline_settings_dict())
            config, _ref, contract, _task_dir = _make_leaf_fixture(root)

            with self.subTest("curate --check read-only local and non-claude refusal"):

                def fake_http(_url: str, _hdrs: dict[str, str], _timeout: float) -> tuple[int, str]:
                    return (200, '{"data":[{"id":"qwen3-32b"}]}')

                with (
                    patch.dict(os.environ, env),
                    patch("agents_remember.cli.curate._runtime", return_value=config),
                ):
                    loaded = load_agentic_settings(config.coordination_root)
                    local_res = run_profile_preflight(
                        loaded, config, "LocalQwen", http_get=fake_http
                    )
                    self.assertTrue(local_res["ok"])
                    self.assertEqual(local_res["kind"], "openai_compatible")
                    with self.assertRaises(CurationBackendError) as codex_ctx:
                        run_profile_preflight(loaded, config, "CloudCodex")
                    self.assertIn(pinned_paseo_version(), str(codex_ctx.exception))

                    parser = argparse.ArgumentParser()
                    add_curate_arguments(parser)
                    with patch(
                        "agents_remember.application.curation_pipeline.backends.preflight._probe_openai_endpoint",
                        return_value={"ok": True, "detail": "endpoint reachable"},
                    ):
                        exit_ok = run_curate_command(
                            parser.parse_args(
                                [
                                    "--config",
                                    config.config_path.as_posix(),
                                    "--profile",
                                    "LocalQwen",
                                    "--check",
                                ]
                            )
                        )
                    self.assertEqual(exit_ok, 0)
                    exit_bad = run_curate_command(
                        parser.parse_args(
                            [
                                "--config",
                                config.config_path.as_posix(),
                                "--profile",
                                "CloudCodex",
                                "--check",
                            ]
                        )
                    )
                    self.assertEqual(exit_bad, 2)

            with self.subTest("writer lease outside memory_root excludes competing caller"):
                assert contract.memory_worktree is not None
                lease_path = curation_lease_path(config.coordination_root, contract.memory_worktree)
                self.assertFalse(lease_path.is_relative_to(contract.memory_worktree.resolve()))
                self.assertTrue(lease_path.is_relative_to(config.coordination_root.resolve()))
                first = acquire_curation_writer_lease(
                    config.coordination_root, contract.memory_worktree
                )
                self.assertIsNotNone(first)
                assert first is not None
                try:
                    second = acquire_curation_writer_lease(
                        config.coordination_root, contract.memory_worktree
                    )
                    self.assertIsNone(second)
                finally:
                    first.close()

    def test_process_liveness_sigterm_deferral_and_spawn_abort(self) -> None:
        with self.subTest("unreadable /proc stays unknown, live pid is alive"):
            me = read_process_identity(os.getpid())
            self.assertIsNotNone(me)
            self.assertEqual(check_process_liveness(me), "alive")
            with patch(
                "agents_remember.cli.pipeline.process_control.read_process_stat",
                return_value="unreadable",
            ):
                self.assertEqual(check_process_liveness(me), "unknown")
            with patch(
                "agents_remember.cli.pipeline.process_control.read_boot_id",
                return_value="other-boot",
            ):
                self.assertEqual(check_process_liveness(me), "dead")

        with self.subTest("stop_pipeline_process honors 35s SIGTERM grace before SIGKILL"):
            self.assertEqual(RETIRE_SIGTERM_GRACE_SECONDS, 35.0)
            sigs, t_now = [], [0.0]
            with (
                patch(
                    "agents_remember.cli.pipeline.process_control.signal_verified_process",
                    side_effect=lambda _id, s: sigs.append(s) or "signaled",
                ),
                patch(
                    "agents_remember.cli.pipeline.process_control.check_process_liveness",
                    side_effect=lambda _id: "dead" if signal.SIGKILL in sigs else "alive",
                ),
            ):
                res_stop = stop_pipeline_process(
                    me, sleep=lambda dt: t_now.__setitem__(0, t_now[0] + dt), clock=lambda: t_now[0]
                )
            self.assertEqual((res_stop, sigs), ("exited", [signal.SIGTERM, signal.SIGKILL]))
            self.assertGreaterEqual(t_now[0], RETIRE_SIGTERM_GRACE_SECONDS)

        with self.subTest("SIGTERM deferred inside commit window and delivered on exit"):
            completed_commit = False
            with (
                self.assertRaises(TerminationRequested),
                sigterm_guard(),
                defer_sigterm_during_commit(),
            ):
                os.kill(os.getpid(), signal.SIGTERM)
                completed_commit = True
            self.assertTrue(completed_commit)

        with (
            self.subTest("detached child aborts with zero writes when parent closes pipe-2 EOF"),
            tempfile.TemporaryDirectory() as tmp,
        ):
            receipt_path = Path(tmp) / "receipt.json"
            initial = {"status": "starting", "agentId": "a-1"}
            receipt_path.write_text(json.dumps(initial), encoding="utf-8")
            (id_r, id_w), (go_r, go_w) = os.pipe(), os.pipe()
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "agents_remember.cli",
                    "_curate-execution",
                    "--receipt",
                    receipt_path.as_posix(),
                    "--daemonize",
                    "--id-fd",
                    str(id_w),
                    "--go-fd",
                    str(go_r),
                ],
                pass_fds=(id_w, go_r),
                close_fds=True,
            )
            os.close(id_w)
            os.close(go_r)
            raw = os.read(id_r, 4096)
            os.close(id_r)
            os.close(go_w)
            proc.wait(timeout=60.0)
            self.assertEqual(
                stop_pipeline_process(json.loads(raw.decode("utf-8")), grace_seconds=2.0), "exited"
            )
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8")), initial)

    def test_intake_code_pass_verification_and_premature_wake_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, ref, contract, task_dir = _make_leaf_fixture(root)
            leaf_path = task_dir / "01_leaf.json"
            code_id = candidate_identity_for_review(
                config, contract, "demo-repo", {"reviewKind": "code"}
            )
            assert code_id is not None
            verdict_rel = "role-reports/reviewer/code-r1.md"
            verdict_file = contract.worktree_group / verdict_rel
            verdict_file.parent.mkdir(parents=True, exist_ok=True)
            verdict_file.write_text("# Code Review\n\nVerdict: PASS\n", encoding="utf-8")

            raw_doc = json.loads(leaf_path.read_text(encoding="utf-8"))
            raw_doc["reviewState"] = {
                "round": 1,
                "pending": False,
                "candidateIdentity": code_id,
                "remainingFindingIds": [],
                "recordedRounds": [
                    {
                        "round": 1,
                        "kind": "code",
                        "findingsRemain": False,
                        "verdict": "pass",
                        "producerChecksConfirmed": True,
                        "verdictRef": verdict_rel,
                    }
                ],
            }
            write_task_doc(task_dir, TaskDocument.model_validate(raw_doc))

            reviewer_receipt = {
                "schema": "ar-role-execution/v1",
                "role": "reviewer",
                "agentId": "rev-1",
                "status": "running",
                "execution": {"kind": "paseo-agent", "agentId": "rev-1"},
            }
            with self.subTest("valid code PASS passes verification"):
                evidence = verify_code_pass_evidence(
                    config,
                    ref,
                    contract,
                    IntakeCheckContext(
                        reviewer_receipt=reviewer_receipt,
                        trigger_messages=[
                            {
                                "senderAgentId": "rev-1",
                                "senderRole": "reviewer",
                                "text": f"Code review PASS ({verdict_rel}); handoff-check verified.",
                            }
                        ],
                        require_reviewer_sender=True,
                    ),
                )
                self.assertEqual(evidence.round_number, 1)
                self.assertEqual(evidence.candidate_identity, code_id)
                self.assertTrue(evidence.producer_list_checked)

            with self.subTest("canonical BLOCK, None verdict, or unconfirmed producer rejected"):
                for patch_round in (
                    {"verdict": "block", "producerChecksConfirmed": True},
                    {"verdict": None, "producerChecksConfirmed": True},
                    {"verdict": "pass", "producerChecksConfirmed": False},
                ):
                    raw_doc["reviewState"]["recordedRounds"][0].update(patch_round)
                    write_task_doc(task_dir, TaskDocument.model_validate(raw_doc))
                    with self.assertRaises(PipelineIntakeError):
                        verify_code_pass_evidence(config, ref, contract)
                raw_doc["reviewState"]["recordedRounds"][0].update(
                    {"verdict": "pass", "producerChecksConfirmed": True}
                )
                write_task_doc(task_dir, TaskDocument.model_validate(raw_doc))

            with self.subTest("premature Manager wake to held seat refused before filing"):
                selection = {
                    "role": "curator",
                    "masterDocumentRef": {
                        "repository": "demo-repo",
                        "path": "261210_demo/task.json",
                    },
                    "taskDocumentRef": ref.model_dump(mode="json"),
                }
                held_receipt = {
                    "agentId": "cur-1",
                    "status": "held",
                    "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
                    "selection": selection,
                    "pipelineLaunchSpec": {"contractPath": contract.contract_path.as_posix()},
                }
                mgr_sender = type("S", (), {"agent_id": "mgr-1", "role": "manager"})()
                with patch(
                    "agents_remember.cli.pipeline.intake.live_leaf_seat_receipt",
                    return_value=(task_dir / "rev.json", reviewer_receipt),
                ):
                    refused = preflight_held_pipeline_intake(
                        config, mgr_sender, held_receipt, "please start early"
                    )
                self.assertIsNotNone(refused)
                assert refused is not None
                self.assertFalse(refused["ok"])
                self.assertEqual(refused["status"], "refused")

            with self.subTest("stale candidateIdentity rejected after code worktree edit"):
                (contract.code_worktree / "src.py").write_text("x = 2\n", encoding="utf-8")
                with self.assertRaises(PipelineIntakeError):
                    verify_code_pass_evidence(config, ref, contract)

    def _assert_host_seat_minted_and_lost_debt(self, config: McpRuntimeConfig, root: Path) -> None:
        events: list[tuple[str, str]] = []

        class _TimeoutHost:
            def host_denied_tools(self, _cfg: Any, _prov: str) -> tuple[str, ...]:
                return ()

            def keeps_tool_copy_out(self, _record: object) -> bool:
                return True

            def build_launch(self, launch: Any) -> dict[str, Any]:
                return {
                    "agent": {"agentId": launch.agent_id},
                    "serverExclusion": {"excluded": True},
                }

            def run_launch(self, *_args: Any, **_kwargs: Any) -> LaunchOutcome:
                return LaunchOutcome(
                    kind="no-answer",
                    message="timeout",
                    lost_agent_id="lost-seat-9",
                )

        backend = HostSeatBackend(
            config=config,
            profile=HostSeatProfileConfig(
                harness="claude", model="claude-sonnet-4-6", max_context=200000, max_tokens=8192
            ),
            options=HostSeatOptions(
                host=cast(Any, _TimeoutHost()),
                scratch_parent=root / "scratch",
                on_seat_change=lambda ev, aid: events.append((ev, aid)),
            ),
        )
        req_call = LLMCallRequest(
            call_id="c1",
            phase="stage1",
            slice_key="k1",
            system_prompt="sys",
            user_prompt="usr",
            max_tokens=512,
        )
        outcome = backend.complete_json(req_call)
        self.assertFalse(outcome.ok)
        self.assertEqual(events[0][0], "minted")
        self.assertIn(("lost", "lost-seat-9"), events)
        self.assertIn("lost-seat-9", backend.uncertain_seat_ids)

    def _assert_uncertain_cloud_debt_settle(
        self, config: McpRuntimeConfig, receipt_dir: Path, receipt: dict[str, Any]
    ) -> None:
        cloud_path = receipt_dir / "curator-cloud.json"
        cloud_path.write_text(
            json.dumps(
                {
                    **receipt,
                    "agentId": "cur-cloud-1",
                    "innerSeatIds": [],
                    "uncertainInnerSeatIds": [],
                }
            ),
            encoding="utf-8",
        )
        record_pipeline_inner_seat_event(cloud_path, "minted", "inner-1")
        record_pipeline_inner_seat_event(cloud_path, "lost", "inner-1")

        def _host(archived: bool, found: bool) -> Any:
            return type(
                "H",
                (),
                {
                    "archive_seat": lambda _s, _c, aid: SeatArchiveReply(
                        agent_id=aid,
                        archived=archived,
                        found=found,
                        already_archived=False,
                        reason=None,
                        text="r",
                    )
                },
            )()

        res = settle_pipeline_inner_seats(config, cloud_path, host=_host(False, False))
        self.assertEqual((len(res.owed), res.owed[0]["agentId"]), (1, "inner-1"))
        res2 = settle_pipeline_inner_seats(config, cloud_path, host=_host(True, True))
        self.assertEqual((res2.owed, res2.archived), ((), ("inner-1",)))

    def test_terminal_occupancy_replay_and_cloud_debt_archival(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, ref, contract, _task_dir = _make_leaf_fixture(root)
            selection = {
                "role": "curator",
                "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
                "taskDocumentRef": ref.model_dump(mode="json"),
            }
            req = RoleDispatchRequest.model_validate({**selection, "requestId": str(uuid.uuid4())})
            receipt_path = _receipt_path(config, req)
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            curator_agent_id = str(uuid.uuid4())
            receipt: dict[str, Any] = {
                "schema": "ar-role-execution/v1",
                "requestId": str(req.request_id),
                "role": "curator",
                "status": "completed",
                "agentId": curator_agent_id,
                "parentAgentId": str(uuid.uuid4()),
                "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
                "pipelineProfile": "LocalQwen",
                "selection": selection,
                "innerSeatIds": [],
                "uncertainInnerSeatIds": [],
                "hostAgentExists": False,
                "heldStoreGeneration": 0,
                "workspace": {
                    "path": contract.worktree_group.as_posix(),
                    "contractPath": contract.contract_path.as_posix(),
                    "lifecycleId": contract.lifecycle_id,
                },
                "execution": {"kind": GUIDED_PIPELINE_EXECUTION_KIND, "agentId": curator_agent_id},
            }
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

            with self.subTest(
                "terminal pipeline seat holds occupancy and preserves status on replay"
            ):
                public = _public_execution(receipt)
                self.assertFalse(public["canStart"])
                self.assertEqual(public["agentId"], curator_agent_id)
                self.assertEqual(public["holderAgentId"], curator_agent_id)
                holder_view: dict[str, Any] = {}
                apply_leaf_holder(holder_view, receipt, "completed", curator_agent_id)
                self.assertEqual(holder_view["holderAgentId"], curator_agent_id)
                ans = started_answer(config, req)
                self.assertEqual(ans["status"], "completed")

                with self.assertRaises(HTTPException) as exc:
                    reconcile_pipeline_leaf_occupancy(
                        config, receipt_path, receipt, _Replacement(None, None, False, None)
                    )
                self.assertEqual(exc.exception.status_code, 409)
                self.assertIn(curator_agent_id, exc.exception.detail)

            with self.subTest("pending-conflict halts teardown with zero stop or archive calls"):
                conflict_p = root / "curator-conflict.json"
                conflict_rec = {
                    **receipt,
                    "retireIntent": {
                        "caller": "manager agent other-mgr",
                        "callerAgentId": "other-mgr",
                        "reason": "prior retire",
                        "at": "2026-12-20T00:00:00Z",
                    },
                }
                conflict_p.write_text(json.dumps(conflict_rec), encoding="utf-8")
                with (
                    patch(
                        "agents_remember.cli.pipeline.worker_lifecycle.stop_pipeline_process",
                        side_effect=AssertionError("must not signal"),
                    ),
                    patch(
                        "agents_remember.cli.pipeline.worker_lifecycle.settle_pipeline_inner_seats",
                        side_effect=AssertionError("must not archive"),
                    ),
                ):
                    opts = PipelineTeardownOptions(
                        reason="retire",
                        interrupt_turn=True,
                        intent=Retirement("manager agent mgr-2", "mgr-2", "second", "second"),
                    )
                    res_c = teardown_pipeline_seat(config, conflict_p, conflict_rec, opts)
                self.assertEqual((res_c.ok, res_c.status), (False, "pending-conflict"))

            with self.subTest("host-free archival for local pipeline makes zero host calls"):
                forbidden_host = type(
                    "F",
                    (),
                    {
                        "read_seat": lambda *_a, **_kw: (_ for _ in ()).throw(
                            AssertionError("read_seat must not be called for local pipeline")
                        ),
                        "archive_seat": lambda *_a, **_kw: (_ for _ in ()).throw(
                            AssertionError("archive_seat must not be called for local pipeline")
                        ),
                    },
                )()
                with patch(
                    "agents_remember.cli.role_launch_archive.host_port", return_value=forbidden_host
                ):
                    preview = LeafAgentArchive(config).archive(contract, dry_run=True)
                    self.assertEqual((preview["owed"], preview["leftAlone"]), ([], []))
                    settled = LeafAgentArchive(config).archive(contract, dry_run=False)
                self.assertEqual((settled["leftAlone"], settled["owed"]), ([], []))
                self.assertEqual(
                    len(settled["archived"])
                    + len(settled["alreadyArchived"])
                    + len(settled["gone"]),
                    1,
                )

            with self.subTest(
                "uncertain inner cloud seat debt stays owed when archive_seat reports found=False"
            ):
                self._assert_uncertain_cloud_debt_settle(config, receipt_path.parent, receipt)

            with self.subTest(
                "HostSeatBackend emits minted before run_launch and tracks uncertain debt"
            ):
                self._assert_host_seat_minted_and_lost_debt(config, root)

    def test_reviewer_delivery_and_canonical_memory_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, ref, contract, task_dir = _make_leaf_fixture(root)
            leaf_path = task_dir / "01_leaf.json"
            assert contract.memory_worktree is not None
            mem_tree = _tree_sha(contract.memory_worktree)
            selection = {
                "role": "curator",
                "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
                "taskDocumentRef": ref.model_dump(mode="json"),
            }
            report_path = (
                task_dir / "notes" / "reports" / "role-launch" / "261210-DM-L1-curator-req1.md"
            )
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text("# Guided Curation Summary\n", encoding="utf-8")
            receipt_path = (
                task_dir / "notes" / "reports" / "role-executions" / "curator-01_leaf.json"
            )
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            mem_verdict = contract.worktree_group / "role-reports" / "reviewer" / "mem-r1.md"
            mem_verdict.parent.mkdir(parents=True, exist_ok=True)
            mem_verdict.write_text(
                "# Memory Review\n\nVerdict: PASS WITH NOTES\n", encoding="utf-8"
            )
            receipt = {
                "schema": "ar-role-execution/v1",
                "requestId": "req1",
                "role": "curator",
                "status": "completed",
                "agentId": "cur-1",
                "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
                "selection": selection,
                "pipelineLaunchSpec": {
                    "leafId": "261210-DM-L1",
                    "contractPath": contract.contract_path.as_posix(),
                },
                "pipelineOutcome": {"codeTree": "abc", "memoryTree": mem_tree},
                "report": {"path": report_path.as_posix(), "canonicalPath": report_path.as_posix()},
            }
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            reviewer_receipt = {
                "agentId": "rev-1",
                "status": "running",
                "execution": {"agentId": "rev-1"},
            }

            with self.subTest("direct delivery to live Reviewer and pendingDelivery fallback"):
                with (
                    patch(
                        "agents_remember.cli.pipeline.delivery_handoff.live_leaf_seat_receipt",
                        return_value=(task_dir / "rev.json", reviewer_receipt),
                    ),
                    patch(
                        "agents_remember.cli.paseo_role_tools.send_role_message",
                        return_value={"ok": True, "status": "accepted"},
                    ),
                ):
                    delivered = deliver_candidate_to_reviewer(
                        config,
                        receipt,
                        code_tree="abc",
                        memory_tree=mem_tree,
                        report_path=report_path.as_posix(),
                    )
                self.assertTrue(delivered["handoffDelivered"])
                self.assertEqual(delivered["deliveryState"], "delivered")

                with (
                    patch(
                        "agents_remember.cli.pipeline.delivery_handoff.live_leaf_seat_receipt",
                        return_value=None,
                    ),
                    patch(
                        "agents_remember.cli.pipeline.delivery_handoff.resolve_live_manager_id",
                        return_value="mgr-live-2",
                    ),
                ):
                    pending = deliver_candidate_to_reviewer(
                        config,
                        receipt,
                        code_tree="abc",
                        memory_tree=mem_tree,
                        report_path=report_path.as_posix(),
                    )
                self.assertFalse(pending["handoffDelivered"])
                self.assertEqual(
                    pending["pendingDelivery"]["reportingManagerAgentId"], "mgr-live-2"
                )

            with self.subTest(
                "canonical memoryReviewState pass-with-notes verified once, stale rejected"
            ):
                rev_sender = type("S", (), {"agent_id": "rev-1", "role": "reviewer"})()
                raw_doc = json.loads(leaf_path.read_text(encoding="utf-8"))
                raw_doc["memoryReviewState"] = {
                    "round": 1,
                    "pending": False,
                    "recordedRounds": [
                        {
                            "round": 1,
                            "kind": "memory",
                            "findingsRemain": False,
                            "verdict": "pass-with-notes",
                            "memoryTree": mem_tree,
                            "verdictRef": "role-reports/reviewer/mem-r1.md",
                        }
                    ],
                }
                write_task_doc(task_dir, TaskDocument.model_validate(raw_doc))

                with patch(
                    "agents_remember.cli.pipeline.memory_pass.live_leaf_seat_receipt",
                    return_value=(task_dir / "rev.json", reviewer_receipt),
                ):
                    ok_ans = handle_pipeline_role_message(
                        config,
                        RoleMessageCall(text="Memory PASS with notes", agent_id="cur-1"),
                        rev_sender,
                        receipt_path,
                        receipt,
                    )
                    self.assertTrue(ok_ans["ok"])
                    self.assertEqual(ok_ans["taken"], "acknowledged-pass")
                    self.assertIn(
                        "Memory Review PASS Acknowledged", report_path.read_text(encoding="utf-8")
                    )
                    # Second consumption refused.
                    with self.assertRaises(_Refused):
                        handle_pipeline_role_message(
                            config,
                            RoleMessageCall(text="Duplicate PASS", agent_id="cur-1"),
                            rev_sender,
                            receipt_path,
                            receipt,
                        )

    def test_dashboard_options_api_paseo_down_and_detached_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_file, env = _write_user_settings(root, _sample_pipeline_settings_dict())
            config, ref, contract, task_dir = _make_leaf_fixture(root)

            with (
                self.subTest(
                    "synthetic curator-pipeline agent, Mode-2 short-circuit, Paseo-down fallback"
                ),
                patch.dict(os.environ, env),
            ):
                loaded = load_agentic_settings(config.coordination_root)
                agent_opt = build_curator_pipeline_agent_option(loaded, paseo_available=True)
                assert agent_opt is not None
                self.assertEqual(agent_opt["id"], CURATOR_PIPELINE_HARNESS)
                models_by_id = {m["id"]: m for m in agent_opt["models"]}
                self.assertTrue(models_by_id["LocalQwen"]["available"])
                self.assertTrue(models_by_id["CloudClaude"]["available"])
                self.assertFalse(models_by_id["CloudCodex"]["available"])
                self.assertIn(
                    pinned_paseo_version(), models_by_id["CloudCodex"]["unavailableReason"]
                )
                self.assertEqual(pipeline_model_options_payload()["efforts"], [])

                fake_ctx = type("Ctx", (), {"role": "curator", "effective_task": None})()
                fallback = enrich_curator_launcher_options(
                    config, fake_ctx, None, paseo_error="connection refused"
                )
                assert fallback is not None
                self.assertEqual(fallback["catalogOrigin"], "curator-pipeline-local")
                self.assertTrue(fallback["roleDefaults"]["available"])
                self.assertEqual(fallback["roleDefaults"]["settingsPath"], user_file.as_posix())

            with self.subTest(
                "detached execution writes canonical report and dead running reconciles"
            ):
                req_id = str(uuid.uuid4())
                report_path = (
                    task_dir / f"notes/reports/role-launch/261210-DM-L1-curator-{req_id}.md"
                )
                scratch_root = contract.worktree_group / "scratch/curator-pipeline" / req_id
                receipt_path = task_dir / "notes/reports/role-executions/curator-exec.json"
                receipt_path.parent.mkdir(parents=True, exist_ok=True)
                receipt = {
                    "schema": "ar-role-execution/v1",
                    "requestId": req_id,
                    "role": "curator",
                    "status": "running",
                    "agentId": str(uuid.uuid4()),
                    "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
                    "pipelineProfile": "LocalQwen",
                    "intakeMode": INTAKE_STANDALONE_DASHBOARD,
                    "repairRound": 1,
                    "heldStoreGeneration": 0,
                    "selection": {
                        "role": "curator",
                        "masterDocumentRef": {
                            "repository": "demo-repo",
                            "path": "261210_demo/task.json",
                        },
                        "taskDocumentRef": ref.model_dump(mode="json"),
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
                        "scratchRoot": scratch_root.as_posix(),
                    },
                    "report": {
                        "path": report_path.as_posix(),
                        "canonicalPath": report_path.as_posix(),
                    },
                }
                receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
                fake_result = CurationRunResult(
                    ok=True,
                    state="completed",
                    stop_reason="completed",
                    run_id="run-1",
                    leaf_id="261210-DM-L1",
                    out_dir=(scratch_root / "round-1").as_posix(),
                    computation_ok=True,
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
                        return_value=fake_result,
                    ),
                    patch(
                        "agents_remember.cli.pipeline.curate_execution.deliver_candidate_to_reviewer",
                        return_value={
                            "handoffDelivered": True,
                            "deliveryState": "delivered",
                            "pendingDelivery": None,
                        },
                    ),
                ):
                    code = execute_pipeline_receipt(receipt_path)
                self.assertEqual(code, 0)
                updated = json.loads(receipt_path.read_text(encoding="utf-8"))
                self.assertEqual(updated["status"], "completed")
                self.assertTrue(report_path.is_file())
                self.assertIn("# Guided Curation Summary", report_path.read_text(encoding="utf-8"))

                # Confirmed-dead running receipt settles to failed.
                dead_path = task_dir / "notes" / "reports" / "role-executions" / "curator-dead.json"
                dead_receipt = {
                    **receipt,
                    "status": "running",
                    "pipelineProcess": {"pid": 999999, "startTicks": 1, "bootId": "dead-boot"},
                }
                dead_path.write_text(json.dumps(dead_receipt), encoding="utf-8")
                settled_dead = reconcile_running_pipeline_receipt(dead_path, dead_receipt)
                self.assertEqual(settled_dead["status"], "failed")
                self.assertEqual(settled_dead["stopReason"], "process_exited_unexpectedly")
        run_preflight_probe_branches(self)
        run_spawn_and_daemon_branches(self)
        run_execute_failure_branches(self)
        run_dispatch_and_intake_branches(self)
        run_pipeline_durability_regressions(self)
        run_pipeline_lifecycle_regressions(self)


if __name__ == "__main__":
    unittest.main()
