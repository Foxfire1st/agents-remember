"""Unit tests for pre-PR master full-check toggle, attestations, sync stale debt, and unpushed default guard (L92-R1..L92-R5)."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agents_remember.application.knowledge_gate.sync_stale import evaluate_sync_stale_entries
from agents_remember.application.knowledge_worklist.classify import Classifier
from agents_remember.application.landing_answer_shapes import project_landing_answer
from agents_remember.application.memory_quality.answer import (
    _is_worklist_quality_failure,
    quality_result_answer,
)
from agents_remember.cli.verify_master_push import _resolve_runtime_inputs
from agents_remember.errors import ContractSidecarError
from agents_remember.kernel.agentic_settings import (
    KNOWN_ROLE_KNOB_FIELDS,
    AgenticSettingsError,
    default_agentic_settings_seed,
    load_agentic_settings,
)
from agents_remember.kernel.coordination_context.contract_sidecars import (
    CONTRACT_SIDECARS_DIR,
    SYNC_STALE_ENTRIES_SCHEMA,
    legacy_sidecar_path,
    write_contract_sidecar,
)
from agents_remember.worktrees.integration.landing_debt.sidecar import verify_pre_pr_attestation
from agents_remember.worktrees.integration.sync_debt.stale_entries import (
    SYNC_STALE_ENTRIES_FILENAME,
    _atomic_write_json_no_symlink,
    _build_sidecar_payload,
    evaluate_and_persist_sync_stale_entries,
    read_sync_stale_entries,
    sync_stale_entries_path,
)
from agents_remember.worktrees.modules.args import WorktreeArgs
from agents_remember.worktrees.modules.models import WorktreeCommandResult
from agents_remember.worktrees.modules.quality.master_full_check import (
    MASTER_FULL_CHECK_NOT_ATTESTED_CODE,
    MASTER_FULL_CHECK_UNCONFIGURED_CODE,
    LocalSeriesGateInput,
    MasterPairIdentity,
    local_series_master_full_check_gate,
    verify_master_push_target,
)
from agents_remember.worktrees.modules.quality.master_full_check_attestation import (
    MASTER_FULL_CHECK_ATTESTATION_SCHEMA,
    atomic_write_attestation,
    attestation_dir,
    attestation_path,
    outside_scratch_base,
    verify_master_attestation,
)
from agents_remember.worktrees.services import (
    SyncStaleEntriesResult,
    SyncStaleEntryItem,
    SyncStaleEntryRequest,
)
from agents_remember.worktrees.sync_source_strategy import CONTRACT_LINE, REPOSITORY_DEFAULT
from agents_remember.worktrees.sync_transaction_completion import _name_memory_repair_debt
from agents_remember.worktrees.sync_transaction_sources import (
    SourceSelection,
    unpushed_default_source_refusal,
)
from agents_remember.worktrees.sync_transaction_state import (
    SyncOperationRecord,
    SyncSideRecord,
)
from agents_remember.worktrees.worktree_contract import WorktreeContract


def _fake_series_contract(root: Path) -> WorktreeContract:
    enclosure = root / "tasks" / "demo" / "01_master"
    enclosure.mkdir(parents=True, exist_ok=True)
    contract_path = enclosure / "series-contract.md"
    contract_path.write_text("# contract\n", encoding="utf-8")
    code_repo = root / "code"
    mem_repo = root / "memory"
    wt_group = root / "worktrees" / "demo" / "01_master-ar"
    code_wt = wt_group / "01_master"
    mem_wt = wt_group / "memory-01_master"
    for folder in (code_repo, mem_repo, code_wt, mem_wt):
        folder.mkdir(parents=True, exist_ok=True)
    return WorktreeContract(
        task_id="01_MASTER",
        workflow_kind="light-task",
        task_root=enclosure,
        task_artifact=enclosure / "task.json",
        contract_path=contract_path,
        coordination_root=root,
        worktree_group=wt_group,
        code_repo_path=code_repo,
        code_worktree=code_wt,
        code_work_branch="ar/01_master",
        code_source_branch="main",
        code_base_commit="1" * 40,
        memory_mode="external",
        memory_repo_path=mem_repo,
        memory_worktree=mem_wt,
        memory_work_branch="ar/01_master",
        memory_source_branch="main",
        memory_base_commit="2" * 40,
        task_name="01_master",
        repo_name="demo",
        kind="series",
    )


class TestMasterFullCheckAndSyncDebtUnit(unittest.TestCase):
    def test_r1_master_full_check_settings_validation_and_user_layer_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            coord = base / "coord"
            repo = base / "repo"
            coord.mkdir()
            (repo / "system").mkdir(parents=True)
            xdg = base / "xdg"
            user_cfg = xdg / "agents-remember" / "settings.json"
            user_cfg.parent.mkdir(parents=True)

            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}):
                with self.subTest("default-false-when-absent"):
                    loaded = load_agentic_settings(coord, repo)
                    self.assertFalse(loaded.quality_gate.master_full_check)
                    self.assertIsNone(loaded.quality_gate.memory_cap_bytes)

                with self.subTest("user-layer-true-and-memory-cap"):
                    user_cfg.write_text(
                        json.dumps(
                            {
                                "orchestration": {
                                    "qualityGate": {
                                        "masterFullCheck": True,
                                        "memoryCapBytes": 4096,
                                    }
                                }
                            }
                        ),
                        encoding="utf-8",
                    )
                    loaded = load_agentic_settings(coord, repo)
                    self.assertTrue(loaded.quality_gate.master_full_check)
                    self.assertEqual(loaded.quality_gate.memory_cap_bytes, 4096)

                with self.subTest("user-layer-false"):
                    user_cfg.write_text(
                        json.dumps({"orchestration": {"qualityGate": {"masterFullCheck": False}}}),
                        encoding="utf-8",
                    )
                    loaded = load_agentic_settings(coord, repo)
                    self.assertFalse(loaded.quality_gate.master_full_check)

                for bad_value in (0, 1, "true", None):
                    with self.subTest(non_boolean=repr(bad_value)):
                        user_cfg.write_text(
                            json.dumps(
                                {"orchestration": {"qualityGate": {"masterFullCheck": bad_value}}}
                            ),
                            encoding="utf-8",
                        )
                        with self.assertRaises(AgenticSettingsError) as ctx:
                            load_agentic_settings(coord, repo)
                        self.assertIn("masterFullCheck", str(ctx.exception))

                user_cfg.write_text(json.dumps({"orchestration": {}}), encoding="utf-8")
                for repo_val in (True, False):
                    with self.subTest(repo_layer_refused=repo_val):
                        (repo / "system" / "settings.json").write_text(
                            json.dumps(
                                {"orchestration": {"qualityGate": {"masterFullCheck": repo_val}}}
                            ),
                            encoding="utf-8",
                        )
                        with self.assertRaises(AgenticSettingsError) as ctx:
                            load_agentic_settings(coord, repo)
                        self.assertIn("masterFullCheck", str(ctx.exception))

                (repo / "system" / "settings.json").unlink()
                with self.subTest("unknown-quality-gate-key-refused"):
                    user_cfg.write_text(
                        json.dumps({"orchestration": {"qualityGate": {"bogus": True}}}),
                        encoding="utf-8",
                    )
                    with self.assertRaises(AgenticSettingsError):
                        load_agentic_settings(coord, repo)

            with self.subTest("role-knobs-and-seed-untouched"):
                self.assertNotIn("masterFullCheck", KNOWN_ROLE_KNOB_FIELDS)
                seed = default_agentic_settings_seed()
                self.assertNotIn("qualityGate", seed.get("orchestration", {}))

    def test_r2_r3_attestation_verification_intent_separation_and_answer_shapes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            contract = _fake_series_contract(root)
            scratch = root / "outside-scratch"
            scratch.mkdir()
            pair_final = MasterPairIdentity(
                repository="demo",
                release_intent="final",
                code_commit="a" * 40,
                code_tree="b" * 40,
                memory_content_commit="c" * 40,
                memory_tree="d" * 40,
                code_base="1" * 40,
                memory_base="2" * 40,
                diff_base="1" * 40,
            )
            pair_ckpt = MasterPairIdentity(
                repository="demo",
                release_intent="checkpoint",
                code_commit="a" * 40,
                code_tree="b" * 40,
                memory_content_commit="c" * 40,
                memory_tree="d" * 40,
                code_base="1" * 40,
                memory_base="2" * 40,
                diff_base="1" * 40,
            )
            with patch(
                "agents_remember.worktrees.modules.quality.master_full_check_attestation.recorded_root",
                return_value=SimpleNamespace(root=scratch),
            ):
                self._assert_attestation_lifecycle(root, scratch, contract, pair_final, pair_ckpt)
                self._assert_sidecar_pre_pr_final_and_manifest_integrity(
                    root, contract, pair_final, pair_ckpt
                )
            self._assert_cli_verify_precedence_and_profile_fail_closed(root, contract, pair_final)
            self._assert_local_series_gate_behaviors(root, contract)
            self._assert_landing_answer_shapes()
            self._assert_non_string_code_answer_projection()

    def _assert_attestation_lifecycle(
        self,
        root: Path,
        scratch: Path,
        contract: WorktreeContract,
        pair_final: MasterPairIdentity,
        pair_ckpt: MasterPairIdentity,
    ) -> None:
        self.assertEqual(outside_scratch_base(contract), scratch)
        att_dir = attestation_dir(contract, pair_final)
        evidence_dir = att_dir / "evidence"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        manifest = evidence_dir / "manifest.json"
        manifest_bytes = b'{"schemaVersion":"quality-gate-manifest/v1"}\n'
        manifest.write_bytes(manifest_bytes)
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()

        record = {
            "schema": MASTER_FULL_CHECK_ATTESTATION_SCHEMA,
            "verdict": "pass",
            "mode": "full",
            "repository": "demo",
            "contractPath": contract.contract_path.resolve().as_posix(),
            "releaseIntent": "final",
            "codeCommit": pair_final.code_commit,
            "codeTree": pair_final.code_tree,
            "memoryContentCommit": pair_final.memory_content_commit,
            "memoryTree": pair_final.memory_tree,
            "codeBase": pair_final.code_base,
            "memoryBase": pair_final.memory_base,
            "diffBase": pair_final.diff_base,
            "profileDigest": "f" * 64,
            "profileSelectionId": "closeout-full",
            "retainedManifestPath": manifest.as_posix(),
            "retainedManifestSha256": manifest_sha,
        }
        written = atomic_write_attestation(contract, pair_final, record)

        with self.subTest("valid-full-attestation"):
            checked = verify_master_attestation(
                contract,
                pair_final,
                require_full=True,
                expected_profile_digest="f" * 64,
                expected_selection_id="closeout-full",
            )
            self.assertTrue(checked.valid, checked)
            self.assertEqual(checked.attestation_path, written)

        with self.subTest("checkpoint-cannot-satisfy-final"):
            ckpt_record = {**record, "releaseIntent": "checkpoint"}
            atomic_write_attestation(contract, pair_ckpt, ckpt_record)
            written.write_text(json.dumps(ckpt_record), encoding="utf-8")
            checked = verify_master_attestation(
                contract,
                pair_final,
                require_full=True,
                expected_profile_digest="f" * 64,
                expected_selection_id="closeout-full",
            )
            self.assertFalse(checked.valid)
            self.assertIn("releaseIntent", checked.reason)

        with self.subTest("profile-digest-and-manifest-tamper-refused"):
            atomic_write_attestation(contract, pair_final, record)
            bad_digest = verify_master_attestation(
                contract,
                pair_final,
                require_full=True,
                expected_profile_digest="0" * 64,
                expected_selection_id="closeout-full",
            )
            self.assertFalse(bad_digest.valid)
            self.assertIn("profileDigest", bad_digest.reason)
            manifest.write_bytes(b"tampered")
            bad_manifest = verify_master_attestation(
                contract,
                pair_final,
                require_full=True,
                expected_profile_digest="f" * 64,
                expected_selection_id="closeout-full",
            )
            self.assertFalse(bad_manifest.valid)
            self.assertIn("digest mismatch", bad_manifest.reason.lower())

        with self.subTest("symlink-attestation-refused"):
            target = root / "elsewhere.json"
            target.write_text(json.dumps(record), encoding="utf-8")
            att_file = attestation_path(contract, pair_final)
            att_file.unlink()
            att_file.symlink_to(target)
            sym = verify_master_attestation(contract, pair_final, require_full=True)
            self.assertFalse(sym.valid)
            self.assertIn("symlink", sym.reason.lower())

    def _assert_landing_answer_shapes(self) -> None:
        with self.subTest("landing-answer-shapes-preserve-pre-pr-and-refusal-detail"):
            preview = project_landing_answer(
                "worktree_integrate",
                {
                    "ok": True,
                    "state": "would-integrate",
                    "prePrPreview": True,
                    "releaseIntent": "final",
                    "codeCommit": "a" * 40,
                    "codeTree": "b" * 40,
                    "memoryContentCommit": "c" * 40,
                    "memoryTree": "d" * 40,
                    "knowledgeGate": {"state": "pass"},
                    "masterFullCheck": {"enabled": False, "state": "disabled"},
                    "summary": "Pre-PR preview passed.",
                },
            )
            assert preview is not None
            for key in (
                "prePrPreview",
                "releaseIntent",
                "codeCommit",
                "codeTree",
                "memoryContentCommit",
                "memoryTree",
                "knowledgeGate",
                "masterFullCheck",
            ):
                self.assertIn(key, preview)

            for code in (
                "knowledge-gate-refused",
                MASTER_FULL_CHECK_NOT_ATTESTED_CODE,
                MASTER_FULL_CHECK_UNCONFIGURED_CODE,
                "master-full-check-failed",
            ):
                refused = project_landing_answer(
                    "worktree_integrate",
                    {
                        "ok": False,
                        "state": "blocked",
                        "code": code,
                        "summary": "Blocked.",
                        "detail": "Run python -m agents_remember.cli.master_full_check ...",
                        "masterFullCheck": {"enabled": True, "state": "not-attested"},
                        "codeCommit": "a" * 40,
                    },
                )
                assert refused is not None
                self.assertIn("detail", refused)
                self.assertIn("masterFullCheck", refused)
                self.assertIn("codeCommit", refused)

    def _assert_non_string_code_answer_projection(self) -> None:
        stale_debt = {
            "staleEntries": [
                {"entryId": f"RLZ-D{i:04d}", "path": f"src/f{i}.py"} for i in range(12)
            ],
            "staleEntryCount": 12,
        }
        next_args = {"contract_path": "/tmp/c/series-contract.md", "dry_run": False}
        non_string_codes: tuple[tuple[str, object], ...] = (
            ("dict", {"plan": "fast-forward", "branch": "ar/master"}),
            ("list", ["code-leg"]),
            ("none", None),
        )
        for state in (
            "atomic-series-source-pair-incomplete",
            "sync-resolution-required",
            "memory-sync-choice-required",
        ):
            for label, raw_code in non_string_codes:
                with self.subTest(sync_state=state, code_kind=label):
                    projected = project_landing_answer(
                        "worktree_sync",
                        {
                            "ok": False,
                            "state": state,
                            "code": raw_code,
                            "summary": "Sync pass requires follow-up.",
                            "detail": "Verbose diagnostic detail.",
                            "nextTool": "worktree_sync",
                            "nextArgs": next_args,
                            "memoryRepairDebt": stale_debt,
                        },
                    )
                    assert projected is not None
                    self.assertIs(projected["ok"], False)
                    self.assertEqual(projected["state"], state)
                    self.assertEqual(projected["code"], raw_code)
                    if label == "dict":
                        self.assertIsInstance(projected["code"], dict)
                    self.assertEqual(projected["nextTool"], "worktree_sync")
                    self.assertEqual(projected["nextArgs"], next_args)
                    self.assertNotIn("detail", projected)
                    debt = projected["memoryRepairDebt"]
                    self.assertEqual(len(debt["staleEntries"]), 10)
                    self.assertEqual(debt["staleEntryCount"], 12)
                    self.assertTrue(debt["staleEntriesTruncated"])

        with self.subTest("state-only-knowledge-gate-refused-raised-and-ok-true"):
            for raw_code in ({"plan": "fast-forward"}, None):
                gate_only = project_landing_answer(
                    "worktree_sync",
                    {
                        "ok": False,
                        "state": "knowledge-gate-refused",
                        "code": raw_code,
                        "summary": "Knowledge gate refused.",
                        "detail": "Rule summary stays visible.",
                    },
                )
                assert gate_only is not None
                self.assertEqual(gate_only["detail"], "Rule summary stays visible.")
                self.assertEqual(gate_only["code"], raw_code)
            raised = project_landing_answer(
                "worktree_sync",
                {
                    "ok": False,
                    "state": "error",
                    "code": "raised",
                    "error": "unexpected failure",
                    "summary": "Raised.",
                    "detail": "Stack detail.",
                },
            )
            assert raised is not None
            self.assertEqual(raised["error"], "unexpected failure")
            self.assertEqual(raised["detail"], "Stack detail.")
            ok_true = project_landing_answer(
                "worktree_sync",
                {
                    "ok": True,
                    "state": "synced",
                    "code": {"plan": "fast-forward"},
                    "summary": "Synced.",
                    "detail": "Kept on ok=True.",
                },
            )
            assert ok_true is not None
            self.assertEqual(ok_true["code"], {"plan": "fast-forward"})
            self.assertEqual(ok_true["detail"], "Kept on ok=True.")

        for label, raw_code in non_string_codes:
            with self.subTest(memory_quality_code_kind=label):
                self.assertFalse(_is_worklist_quality_failure({}, {"code": raw_code}))
                self.assertTrue(
                    _is_worklist_quality_failure(
                        {"knowledgeWorklist": {"state": "incomplete"}}, {"code": raw_code}
                    )
                )
                self.assertTrue(
                    _is_worklist_quality_failure(
                        {"knowledgeGate": {"state": "refused"}}, {"code": raw_code}
                    )
                )
                mq_ans = quality_result_answer(
                    {"ok": False, "code": raw_code, "checklistStatus": "action-required"}
                )
                self.assertIs(mq_ans["ok"], False)
                self.assertEqual(mq_ans["status"], "failed")
                self.assertIn("error", mq_ans)
                self.assertIn("nextAction", mq_ans)

        for str_code in (
            "action-required",
            "not-ready",
            "curator-coherence-knowledge-gate-refused",
        ):
            with self.subTest(memory_quality_worklist_code=str_code):
                self.assertTrue(_is_worklist_quality_failure({}, {"code": str_code}))

    def _assert_sidecar_pre_pr_final_and_manifest_integrity(
        self,
        root: Path,
        contract: WorktreeContract,
        pair_final: MasterPairIdentity,
        pair_ckpt: MasterPairIdentity,
    ) -> None:
        att_dir = attestation_dir(contract, pair_final)
        manifest = att_dir / "evidence" / "manifest.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest_bytes = b'{"schemaVersion":"quality-gate-manifest/v1"}\n'
        manifest.write_bytes(manifest_bytes)
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        base_record = {
            "schema": MASTER_FULL_CHECK_ATTESTATION_SCHEMA,
            "verdict": "pass",
            "mode": "full",
            "repository": "demo",
            "contractPath": contract.contract_path.resolve().as_posix(),
            "releaseIntent": "final",
            "codeCommit": pair_final.code_commit,
            "codeTree": pair_final.code_tree,
            "memoryContentCommit": pair_final.memory_content_commit,
            "memoryTree": pair_final.memory_tree,
            "codeBase": pair_final.code_base,
            "memoryBase": pair_final.memory_base,
            "diffBase": pair_final.diff_base,
            "retainedManifestPath": manifest.as_posix(),
            "retainedManifestSha256": manifest_sha,
        }
        with (
            patch(
                "agents_remember.worktrees.integration.landing_debt.sidecar._attested_side_matches",
                return_value=True,
            ),
            patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root / "xdg-l93")}),
        ):
            with self.subTest("sidecar-checkpoint-cannot-satisfy-final"):
                att_file = attestation_path(contract, pair_final)
                if att_file.exists() or att_file.is_symlink():
                    att_file.unlink()
                atomic_write_attestation(
                    contract, pair_ckpt, {**base_record, "releaseIntent": "checkpoint"}
                )
                self.assertEqual(
                    verify_pre_pr_attestation(
                        contract,
                        code_commit=pair_final.code_commit,
                        memory_commit=pair_final.memory_content_commit,
                    ),
                    "bypassed",
                )

            with self.subTest("sidecar-final-valid-and-tampered-manifest-refused"):
                atomic_write_attestation(contract, pair_final, base_record)
                self.assertEqual(
                    verify_pre_pr_attestation(
                        contract,
                        code_commit=pair_final.code_commit,
                        memory_commit=pair_final.memory_content_commit,
                    ),
                    "passed",
                )
                manifest.write_bytes(b"tampered-manifest")
                self.assertEqual(
                    verify_pre_pr_attestation(
                        contract,
                        code_commit=pair_final.code_commit,
                        memory_commit=pair_final.memory_content_commit,
                    ),
                    "bypassed",
                )

    def _assert_cli_verify_precedence_and_profile_fail_closed(
        self,
        root: Path,
        contract: WorktreeContract,
        pair_final: MasterPairIdentity,
    ) -> None:
        with self.subTest("verify-master-push-config-outranks-ancestor-walk"):
            ws = root / "precedence-ws"
            repo_dir = ws / "demo-repo"
            repo_dir.mkdir(parents=True)
            (ws / "ar-coordination" / "tasks").mkdir(parents=True)
            explicit_coord = root / "explicit-coord"
            explicit_coord.mkdir()
            env_coord = root / "env-coord"
            env_coord.mkdir()
            cfg_file = root / "mcp-settings.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "coordinationRoot": explicit_coord.as_posix(),
                        "repositories": {"demo": {"certificationProfile": "ci/profile.json"}},
                    }
                ),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"AR_COORDINATION_ROOT": ""}, clear=False):
                resolved_cfg, profiles = _resolve_runtime_inputs(
                    repo_dir, config_path=cfg_file, coordination_root=None
                )
                self.assertEqual(resolved_cfg, explicit_coord)
                self.assertEqual(profiles, {"demo": Path("ci/profile.json")})
            with patch.dict(os.environ, {"AR_COORDINATION_ROOT": env_coord.as_posix()}):
                resolved_env, _ = _resolve_runtime_inputs(
                    repo_dir, config_path=cfg_file, coordination_root=None
                )
                self.assertEqual(resolved_env, env_coord)

        with self.subTest("verify-master-push-fails-closed-without-profile"):
            xdg = root / "xdg-push-fail-closed"
            user_cfg = xdg / "agents-remember" / "settings.json"
            user_cfg.parent.mkdir(parents=True, exist_ok=True)
            user_cfg.write_text(
                json.dumps({"orchestration": {"qualityGate": {"masterFullCheck": True}}}),
                encoding="utf-8",
            )
            mod = "agents_remember.worktrees.modules.quality.master_full_check"
            with (
                patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg)}),
                patch(f"{mod}._find_matching_series_contract", return_value=(contract, "code")),
                patch(f"{mod}.resolve_release_intent", return_value="final"),
                patch(f"{mod}.resolve_master_pair", return_value=pair_final),
            ):
                for profiles_arg in (None, {}):
                    res = verify_master_push_target(
                        contract.code_repo_path,
                        contract.code_work_branch,
                        pair_final.code_commit,
                        coordination_root=contract.coordination_root,
                        certification_profiles=profiles_arg,
                    )
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["code"], MASTER_FULL_CHECK_UNCONFIGURED_CODE)

    def _assert_local_series_gate_behaviors(self, root: Path, contract: WorktreeContract) -> None:
        gate_off_xdg = root / "xdg-local-off"
        gate_on_xdg = root / "xdg-local-on"
        for folder, enabled in ((gate_off_xdg, False), (gate_on_xdg, True)):
            cfg = folder / "agents-remember" / "settings.json"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(
                json.dumps({"orchestration": {"qualityGate": {"masterFullCheck": enabled}}}),
                encoding="utf-8",
            )
        mod = "agents_remember.worktrees.modules.quality.master_full_check"
        args_with_prof = WorktreeArgs(
            contract_path=contract.contract_path,
            code_repository_name="demo",
            certification_profile=Path("ci/profile.json"),
        )
        gate_dry = LocalSeriesGateInput("a" * 40, "c" * 40, "1" * 40, "2" * 40, dry_run=True)
        gate_apply = LocalSeriesGateInput("a" * 40, "c" * 40, "1" * 40, "2" * 40, dry_run=False)

        with (
            self.subTest("local-series-disabled-reports-on-dry-run-and-preserves-apply-parity"),
            patch.dict(os.environ, {"XDG_CONFIG_HOME": str(gate_off_xdg)}),
        ):
            blocked_dry, info_dry = local_series_master_full_check_gate(
                contract, args_with_prof, gate_dry
            )
            self.assertIsNone(blocked_dry)
            self.assertEqual(info_dry, {"enabled": False, "state": "disabled"})
            blocked_apply, info_apply = local_series_master_full_check_gate(
                contract, args_with_prof, gate_apply
            )
            self.assertIsNone(blocked_apply)
            self.assertIsNone(info_apply)

        with (
            patch.dict(os.environ, {"XDG_CONFIG_HOME": str(gate_on_xdg)}),
            patch(f"{mod}.require_git", return_value="b" * 40),
            patch(
                "agents_remember.worktrees.integration.master_review_gate.status_payload",
                return_value={},
            ),
        ):
            with (
                self.subTest("local-series-profile-admission-failure-does-not-run-producer"),
                patch(f"{mod}._profile_expectation", side_effect=ValueError("bad profile")),
                patch(f"{mod}.produce_master_full_check") as mock_produce,
            ):
                blocked, info = local_series_master_full_check_gate(
                    contract, args_with_prof, gate_apply
                )
                assert blocked is not None
                self.assertIsNone(info)
                self.assertEqual(blocked.payload["code"], MASTER_FULL_CHECK_UNCONFIGURED_CODE)
                self.assertNotIn("prePrPreview", blocked.payload)
                mock_produce.assert_not_called()

            with (
                self.subTest("local-series-apply-catches-dagger-runtime-error"),
                patch(f"{mod}._profile_expectation", return_value=("f" * 64, "closeout-full")),
                patch(
                    f"{mod}.verify_master_attestation",
                    return_value=SimpleNamespace(
                        valid=False, reason="missing", attestation_path=None
                    ),
                ),
                patch(f"{mod}.produce_master_full_check", side_effect=RuntimeError("dagger down")),
            ):
                blocked, info = local_series_master_full_check_gate(
                    contract, args_with_prof, gate_apply
                )
                assert blocked is not None
                self.assertIsNone(info)
                self.assertEqual(blocked.payload["code"], "master-full-check-failed")
                self.assertNotIn("prePrPreview", blocked.payload)
                mfc = blocked.payload["masterFullCheck"]
                assert isinstance(mfc, dict)
                self.assertEqual(mfc["state"], "failed")

    def test_r4_sync_stale_entries_sidecar_completion_debt_and_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            contract = _fake_series_contract(root)
            sidecar_path = sync_stale_entries_path(contract)
            self._assert_sidecar_atomic_and_unreadable(root, contract, sidecar_path)
            self._assert_sidecar_preservation_and_inline_bounding(contract, sidecar_path)
            self._assert_classifier_prunes_when_current()

    def _assert_sidecar_atomic_and_unreadable(
        self, root: Path, contract: WorktreeContract, sidecar_path: Path
    ) -> None:
        with self.subTest("atomic-sidecar-and-symlink-guard"):
            payload = _build_sidecar_payload(
                code_head="1" * 40,
                memory_head="2" * 40,
                result=SyncStaleEntriesResult(
                    evaluated=True,
                    entries=(
                        SyncStaleEntryItem(
                            entry_id="RLZ-AAA111",
                            invariant="INV-111111",
                            path="src/alpha.py",
                            state="stale",
                            reason="code-changed",
                        ),
                    ),
                ),
            )
            written = _atomic_write_json_no_symlink(sidecar_path, payload)
            self.assertEqual(written.name, SYNC_STALE_ENTRIES_FILENAME)
            loaded = read_sync_stale_entries(contract.contract_path)
            assert loaded is not None
            self.assertEqual(len(loaded["entries"]), 1)
            self.assertEqual(loaded["entries"][0]["entryId"], "RLZ-AAA111")

            outside = root / "outside.json"
            outside.write_text("{}", encoding="utf-8")
            written.unlink()
            written.symlink_to(outside)
            with self.assertRaises(ContractSidecarError):
                read_sync_stale_entries(contract.contract_path)
            written.unlink()
        self._assert_lstat_fallback_and_migration(root, contract, sidecar_path)

    def _assert_lstat_fallback_and_migration(
        self, root: Path, contract: WorktreeContract, sidecar_path: Path
    ) -> None:
        with self.subTest("lstat-genuine-absence-fallback-and-refusals"):
            legacy = legacy_sidecar_path(contract.contract_path, SYNC_STALE_ENTRIES_FILENAME)
            valid_legacy = _build_sidecar_payload(
                code_head="a" * 40,
                memory_head="b" * 40,
                result=SyncStaleEntriesResult(evaluated=True, entries=()),
            )
            legacy.write_text(json.dumps(valid_legacy), encoding="utf-8")
            if sidecar_path.parent.exists():
                for child in list(sidecar_path.parent.iterdir()):
                    child.unlink()
                sidecar_path.parent.rmdir()
            from_legacy = read_sync_stale_entries(contract.contract_path)
            assert from_legacy is not None
            self.assertEqual(from_legacy["codeHead"], "a" * 40)

            sidecar_path.parent.write_text("not-a-dir", encoding="utf-8")
            with self.assertRaises(ContractSidecarError):
                read_sync_stale_entries(contract.contract_path)
            sidecar_path.parent.unlink()

            real_dir = root / "real-sidecars"
            real_dir.mkdir(exist_ok=True)
            sidecar_path.parent.symlink_to(real_dir)
            with self.assertRaises(ContractSidecarError):
                read_sync_stale_entries(contract.contract_path)
            sidecar_path.parent.unlink()

            sidecar_path.parent.mkdir(parents=True, exist_ok=True)
            sidecar_path.write_text("{broken", encoding="utf-8")
            with self.assertRaises(ContractSidecarError):
                read_sync_stale_entries(contract.contract_path)
            sidecar_path.unlink()

            legacy.unlink()
            target_file = root / "legacy-target.json"
            target_file.write_text(json.dumps(valid_legacy), encoding="utf-8")
            legacy.symlink_to(target_file)
            with self.assertRaises(ContractSidecarError):
                read_sync_stale_entries(contract.contract_path)
            legacy.unlink()

            symlink_parent = root / "symlink-task-dir"
            symlink_parent.symlink_to(contract.contract_path.parent)
            with self.assertRaises(ContractSidecarError):
                read_sync_stale_entries(symlink_parent / "series-contract.md")
            symlink_parent.unlink()
        self._assert_write_migration_cleanup(root, contract, legacy, valid_legacy)

    def _assert_write_migration_cleanup(
        self, root: Path, contract: WorktreeContract, legacy: Path, valid_legacy: dict[str, object]
    ) -> None:
        with self.subTest("write-migration-and-preserved-canonical-on-cleanup-error"):
            legacy.write_text(json.dumps(valid_legacy), encoding="utf-8")
            migrated = write_contract_sidecar(
                contract.contract_path,
                SYNC_STALE_ENTRIES_FILENAME,
                SYNC_STALE_ENTRIES_SCHEMA,
                valid_legacy,
            )
            self.assertEqual(migrated.parent.name, CONTRACT_SIDECARS_DIR)
            self.assertTrue(migrated.is_file())
            self.assertFalse(legacy.exists())

            legacy.write_text(json.dumps({"schema": "other/v1"}), encoding="utf-8")
            with self.assertRaises(ContractSidecarError) as err:
                write_contract_sidecar(
                    contract.contract_path,
                    SYNC_STALE_ENTRIES_FILENAME,
                    SYNC_STALE_ENTRIES_SCHEMA,
                    valid_legacy,
                )
            self.assertIn("preserved", str(err.exception))
            self.assertIn("retry", str(err.exception))
            self.assertTrue(migrated.is_file())
            self.assertTrue(legacy.is_file())
            legacy.unlink()
            migrated.unlink()

        with self.subTest("unreadable-distinct-from-zero-debt"):
            unreadable = evaluate_sync_stale_entries(
                SyncStaleEntryRequest(
                    memory_repository=root / "missing-mem",
                    memory_commit="2" * 40,
                    memory_bases=(),
                    code_repository=root / "missing-code",
                    code_commit="1" * 40,
                    code_bases=(),
                )
            )
            self.assertFalse(unreadable.evaluated)
            self.assertTrue(unreadable.unreadable_reason)

    def _assert_sidecar_preservation_and_inline_bounding(
        self, contract: WorktreeContract, sidecar_path: Path
    ) -> None:
        with self.subTest("already-current-preserves-prior-sidecar"):
            existing_payload = _build_sidecar_payload(
                code_head="1" * 40,
                memory_head="2" * 40,
                result=SyncStaleEntriesResult(
                    evaluated=True,
                    entries=(
                        SyncStaleEntryItem(
                            entry_id="PRF-BBB222",
                            invariant="INV-222222",
                            path="src/keep.py",
                            state="stale",
                            reason="code-changed",
                        ),
                    ),
                ),
            )
            _atomic_write_json_no_symlink(sidecar_path, existing_payload)
            noop_record = SyncOperationRecord(
                generation=1,
                taskId=contract.task_id,
                contractKind="series",
                contractPath=contract.contract_path.as_posix(),
                codeBaseFrom="1" * 40,
                phase="completed",
                createdAt="2026-12-14T00:00:00+00:00",
                updatedAt="2026-12-14T00:00:00+00:00",
                code=SyncSideRecord(
                    side="code",
                    repository=contract.code_repo_path.as_posix(),
                    worktree=contract.code_worktree.as_posix(),
                    workBranch=contract.code_work_branch,
                    sourceBranch=contract.code_source_branch,
                    preSyncHead="1" * 40,
                    sourceCommit="1" * 40,
                    backupRef="refs/agents-remember/sync/b-code",
                    sourceBackupRef="refs/agents-remember/sync/sb-code",
                    baseBackupRef="refs/agents-remember/sync/bb-code",
                    plan="already-current",
                    resultHead="1" * 40,
                ),
                memory=SyncSideRecord(
                    side="memory",
                    repository=contract.memory_repo_path.as_posix()
                    if contract.memory_repo_path
                    else "",
                    worktree=contract.memory_worktree.as_posix()
                    if contract.memory_worktree
                    else "",
                    workBranch=contract.memory_work_branch,
                    sourceBranch=contract.memory_source_branch,
                    preSyncHead="2" * 40,
                    sourceCommit="2" * 40,
                    backupRef="refs/agents-remember/sync/b-mem",
                    sourceBackupRef="refs/agents-remember/sync/sb-mem",
                    baseBackupRef="refs/agents-remember/sync/bb-mem",
                    plan="already-current",
                    resultHead="2" * 40,
                ),
            )
            preserved = evaluate_and_persist_sync_stale_entries(contract, noop_record)
            assert preserved is not None
            self.assertEqual(preserved["entries"][0]["entryId"], "PRF-BBB222")

        with self.subTest("completion-debt-shape-and-inline-bounding"):
            many = tuple(
                SyncStaleEntryItem(
                    entry_id=f"RLZ-ID{i:04d}",
                    invariant="INV-111111",
                    path=f"src/f{i}.py",
                    state="stale",
                    reason="code-changed",
                )
                for i in range(15)
            )
            _atomic_write_json_no_symlink(
                sidecar_path,
                _build_sidecar_payload(
                    code_head="1" * 40,
                    memory_head="2" * 40,
                    result=SyncStaleEntriesResult(evaluated=True, entries=many),
                ),
            )
            cmd_result = WorktreeCommandResult(0, {"state": "synced"})
            _name_memory_repair_debt(cmd_result, noop_record, contract)
            debt = cmd_result.payload.get("memoryRepairDebt")
            assert isinstance(debt, dict)
            self.assertEqual(debt["staleEntryCount"], 15)
            projected = project_landing_answer(
                "worktree_sync",
                {"ok": True, "state": "synced", "memoryRepairDebt": debt},
            )
            assert projected is not None
            self.assertEqual(len(projected["memoryRepairDebt"]["staleEntries"]), 10)
            self.assertEqual(projected["memoryRepairDebt"]["staleEntryCount"], 15)
            self.assertTrue(projected["memoryRepairDebt"]["staleEntriesTruncated"])

    def _assert_classifier_prunes_when_current(self) -> None:
        with self.subTest("classifier-is-stale-at-base-prunes-when-current"):
            anchor_stale = SimpleNamespace(
                blob="old-blob",
                content="old-content",
                locator=SimpleNamespace(to_document=lambda: {"lines": [1, 1]}),
            )
            anchor_fresh = SimpleNamespace(
                blob="cur-blob",
                content="cur-content",
                locator=SimpleNamespace(to_document=lambda: {"lines": [1, 1]}),
            )
            base_side = SimpleNamespace(
                entries={
                    "RLZ-STALE": SimpleNamespace(
                        path="src/demo.py",
                        entry=SimpleNamespace(anchor=anchor_stale),
                    ),
                    "PRF-FRESH": SimpleNamespace(
                        path="src/demo.py",
                        entry=SimpleNamespace(anchor=anchor_fresh),
                    ),
                }
            )
            code_side = SimpleNamespace(base=lambda: {"src/demo.py": "cur-blob"})
            clf = Classifier(base=base_side, code=code_side, renames={})  # type: ignore[arg-type]
            with patch.object(clf, "_resolve", return_value=SimpleNamespace(content="cur-content")):
                self.assertTrue(clf.is_stale_at_base("RLZ-STALE"))
                self.assertFalse(clf.is_stale_at_base("PRF-FRESH"))

    def test_r5_unpushed_default_source_refusal_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            contract = _fake_series_contract(Path(tmp))
            sources = SourceSelection(
                strategy=REPOSITORY_DEFAULT,
                code_branch="main",
                code_tip="a" * 40,
                memory_branch="main",
                memory_tip="b" * 40,
                external=True,
            )
            contract_line_default = SourceSelection(
                strategy=CONTRACT_LINE,
                code_branch="main",
                code_tip="a" * 40,
                memory_branch="main",
                memory_tip="b" * 40,
                external=True,
            )
            contract_line_feature = SourceSelection(
                strategy=CONTRACT_LINE,
                code_branch="sprint",
                code_tip="a" * 40,
                memory_branch="sprint",
                memory_tip="b" * 40,
                external=True,
            )
            with (
                patch(
                    "agents_remember.worktrees.sync_transaction_sources.repository_default_branch_of",
                    return_value="main",
                ),
                patch(
                    "agents_remember.worktrees.sync_transaction_sources.canonical_local_branch",
                    side_effect=lambda _repo, branch: branch,
                ),
            ):
                self._assert_r5_cases(
                    contract, sources, contract_line_default, contract_line_feature
                )

    def _assert_r5_cases(
        self,
        contract: WorktreeContract,
        sources: SourceSelection,
        contract_line_default: SourceSelection,
        contract_line_feature: SourceSelection,
    ) -> None:
        mod = "agents_remember.worktrees.sync_transaction_sources"
        with self.subTest("no-upstream-allowed"), patch(f"{mod}.upstream_ref", return_value=None):
            self.assertIsNone(unpushed_default_source_refusal(contract, sources))

        with (
            self.subTest("pushed-or-behind-allowed"),
            patch(f"{mod}.upstream_ref", return_value="origin/main"),
            patch(f"{mod}.ahead_behind", return_value=(0, 3)),
        ):
            self.assertIsNone(unpushed_default_source_refusal(contract, sources))

        with (
            self.subTest("ahead-refused-on-repository-default"),
            patch(f"{mod}.upstream_ref", return_value="origin/main"),
            patch(f"{mod}.ahead_behind", return_value=(2, 0)),
        ):
            refused = unpushed_default_source_refusal(contract, sources)
            assert refused is not None
            self.assertIn("unpushed", refused[0].lower())
            self.assertIn("origin/main", refused[1])

        with (
            self.subTest("diverged-refused-on-contract-line-default"),
            patch(f"{mod}.upstream_ref", return_value="origin/main"),
            patch(f"{mod}.ahead_behind", return_value=(1, 4)),
        ):
            refused = unpushed_default_source_refusal(contract, contract_line_default)
            assert refused is not None
            self.assertIn("origin/main", refused[1])

        with (
            self.subTest("non-default-contract-line-allowed"),
            patch(f"{mod}.upstream_ref", return_value="origin/sprint"),
            patch(f"{mod}.ahead_behind", return_value=(5, 0)),
        ):
            self.assertIsNone(unpushed_default_source_refusal(contract, contract_line_feature))


if __name__ == "__main__":
    unittest.main()
