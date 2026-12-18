"""Deterministic subtest-packed tests for target confinement, rollback, KIC delta & scoped repair."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.config import (
    HarnessAbort,
    PipelineARSettings,
    PipelineConfig,
    StopReason,
)
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import (
    CHECKPOINT_FILENAME,
    capture_live_tree,
    load_post_mqc_checkpoint,
)
from agents_remember.application.curation_pipeline.stage3_repair_scope import (
    RepairVerdictSpec,
    SealedFindingSpec,
    capture_memory_bytes_snapshot,
    check_merged_work_confinement,
    check_patch_target_confinement,
    derive_repair_target_scope,
    load_repair_verdict_spec,
    restore_memory_bytes_snapshot,
    snapshot_memory_files,
    verify_memory_diff_confinement,
)
from agents_remember.application.curation_pipeline.stage3_review_repair import (
    _check_scoped_record_errors,
    _format_scoped_record_errors,
    run_scoped_review_repair,
)
from agents_remember.cli.curate_execution import execute_pipeline_receipt
from curation_pipeline_repair_fixtures import (
    ScriptedBackend,
    build_full_repair_backend,
    build_leaf_world,
    make_repair_receipt_fixture,
    sample_checkpoint,
    write_repair_verdict_fixture,
)


def _assert_scoped_reask_formatting(tc: unittest.TestCase) -> None:
    base_entry = {
        "id": "ENT-1",
        "statement": "One invariant.",
        "kind": "clause",
        "disposition": "satisfied",
        "evidence": "proof",
        "found_at": [],
    }
    for raw_target, expected_phrase in (
        ({"path": "secret/file.py", "locator": {"kind": "file"}}, "Received an object."),
        ("secret-raw-target", "Received a string."),
        (42, "Received a number."),
        (True, "Received a boolean."),
    ):
        patch_obj = {"upsert_entries": [{**base_entry, "target": raw_target}]}
        formatted = _format_scoped_record_errors(_check_scoped_record_errors(patch_obj), patch_obj)
        tc.assertIn("upsert_entries[1] (ENT-1)", formatted)
        tc.assertIn(
            "'target' must be a JSON array, even for a single target. "
            'Example: "target": [{"path": "relative/file.py", "locator": {"kind": "file"}}].',
            formatted,
        )
        tc.assertIn(expected_phrase, formatted)
        tc.assertNotIn("secret/file.py", formatted)
        tc.assertNotIn("secret-raw-target", formatted)
        tc.assertNotIn(" | ", formatted)
    valid_one = {
        "upsert_entries": [
            {
                **base_entry,
                "target": [
                    {
                        "path": "src/app.py",
                        "locator": {"kind": "file"},
                        "rationale": "Owns the rule.",
                    }
                ],
            }
        ]
    }
    tc.assertEqual(_check_scoped_record_errors(valid_one), [])
    mixed = {
        "upsert_entries": [
            valid_one["upsert_entries"][0],
            {**base_entry, "id": "ENT-2", "target": {"path": "x.py"}},
        ]
    }
    mixed_fmt = _format_scoped_record_errors(_check_scoped_record_errors(mixed), mixed)
    tc.assertIn("upsert_entries[2] (ENT-2)", mixed_fmt)
    tc.assertIn("Received an object.", mixed_fmt)
    ev_patch = {
        "upsert_entries": [
            {**base_entry, "id": "ENT-EV", "target": [], "evidence": {"k": "raw-secret"}}
        ]
    }
    ev_fmt = _format_scoped_record_errors(_check_scoped_record_errors(ev_patch), ev_patch)
    tc.assertIn("upsert_entries[1] (ENT-EV)", ev_fmt)
    tc.assertIn("'evidence' must be a JSON string or a JSON array of strings.", ev_fmt)
    tc.assertIn("Received an object.", ev_fmt)
    tc.assertNotIn("raw-secret", ev_fmt)
    ref_patch = {
        "upsert_history": [
            {
                "subject": "INV-AAA111",
                "disposition": "kept",
                "reason": "Still holds.",
                "ref": "not-an-object-raw",
                "considered": "not-a-list-raw",
            }
        ]
    }
    ref_fmt = _format_scoped_record_errors(_check_scoped_record_errors(ref_patch), ref_patch)
    tc.assertIn("upsert_history[1] (INV-AAA111)", ref_fmt)
    tc.assertIn("'ref' must be a JSON object", ref_fmt)
    tc.assertIn("Received a string.", ref_fmt)
    tc.assertIn("'considered' must be a JSON array", ref_fmt)
    tc.assertNotIn("not-an-object-raw", ref_fmt)
    tc.assertNotIn("not-a-list-raw", ref_fmt)
    no_guess = _format_scoped_record_errors(
        [
            {"where": "entries[9] (ENT-X)", "message": "'target' is a list"},
            {"where": "entries[1] (ENT-Y)", "message": "unrelated defect"},
        ],
        {},
    )
    tc.assertIn("upsert_entries[9] (ENT-X)", no_guess)
    tc.assertNotIn("Received ", no_guess)
    tc.assertIn("upsert_entries[1] (ENT-Y): unrelated defect", no_guess)


def _assert_scoped_reask_roundtrip(
    tc: unittest.TestCase,
    root: Path,
    cfg: PipelineConfig,
    contract: Any,
    task_dir: Path,
) -> None:
    ckpt_r, ct_r, mt_r = sample_checkpoint(contract, root / "round-1-reask")
    vj_r, vs_r = write_repair_verdict_fixture(root, ckpt_r, ct_r, mt_r, task_dir)
    entry_head = {
        "id": "ENT-R100",
        "invariant_id": "INV-AAA111",
        "statement": "Rule.",
        "kind": "clause",
        "disposition": "satisfied",
        "evidence": "ev",
        "found_at": [],
    }
    bad_attempt_1 = {
        "upsert_entries": [
            {
                **entry_head,
                "target": {
                    "path": "src/app.py",
                    "locator": {"kind": "file"},
                    "rationale": "secret-attempt1-token",
                },
            }
        ],
        "upsert_records": [],
        "upsert_history": [],
    }
    bad_attempt_2 = {
        "upsert_entries": [{**entry_head, "target": "secret-attempt2-token"}],
        "upsert_records": [],
        "upsert_history": [],
    }
    pre_snap = capture_memory_bytes_snapshot(contract.memory_worktree)
    fail_backend = ScriptedBackend([{"items": []}, bad_attempt_1, bad_attempt_2])
    res_fail = run_scoped_review_repair(
        cfg, repair_verdict_path=vj_r, expected_verdict_sha256=vs_r, backend=fail_backend
    )
    tc.assertEqual(res_fail.stop_reason, "gate_failed")
    tc.assertEqual(res_fail.phases["stop"]["reason"], "repair_exhausted")
    reask_prompt = fail_backend.calls[-1].user_prompt
    tc.assertIn("upsert_entries[1] (ENT-R100)", reask_prompt)
    tc.assertIn("Received an object.", reask_prompt)
    tc.assertIn('"target": [{"path": "relative/file.py"', reask_prompt)
    tc.assertNotIn("secret-attempt1-token", reask_prompt)
    tc.assertIn("upsert_entries[1] (ENT-R100)", res_fail.detail)
    tc.assertIn("Received a string.", res_fail.detail)
    tc.assertNotIn("Received an object.", res_fail.detail)
    tc.assertNotIn("secret-attempt2-token", res_fail.detail)
    tc.assertEqual(capture_memory_bytes_snapshot(contract.memory_worktree), pre_snap)
    denied_backend = ScriptedBackend(
        [
            {"items": []},
            bad_attempt_1,
            {"upsert_records": [{"id": "INV-UNLISTED", "kind": "invariant", "statement": "x"}]},
        ]
    )
    res_denied = run_scoped_review_repair(
        cfg, repair_verdict_path=vj_r, expected_verdict_sha256=vs_r, backend=denied_backend
    )
    tc.assertEqual(res_denied.stop_reason, "repair_target_violation")
    valid_attempt_2 = {
        "upsert_entries": [
            {
                **entry_head,
                "target": [
                    {"path": "src/app.py", "locator": {"kind": "file"}, "rationale": "Owns rule."}
                ],
            }
        ],
        "upsert_records": [],
        "upsert_history": [],
    }
    pass_backend = ScriptedBackend([{"items": []}, bad_attempt_1, valid_attempt_2])
    coh_file = root / "coh_r100.json"
    coh_file.write_text(json.dumps({"candidates": []}), encoding="utf-8")

    def _fake_write_ok(_self: Any, _path: Path, *, commit: bool = True) -> dict[str, Any]:
        if commit:
            inv_p = contract.memory_worktree / "knowledge/invariants/INV-AAA111.json"
            inv_p.parent.mkdir(parents=True, exist_ok=True)
            inv_p.write_text(
                json.dumps({"id": "INV-AAA111", "statement": "Updated."}) + "\n", encoding="utf-8"
            )
        return {"ok": True, "state": "written", "problems": []}

    with (
        patch.object(InProcessARBridge, "write_handoff", new=_fake_write_ok),
        patch.object(
            InProcessARBridge,
            "memory_quality_check",
            return_value={
                "ok": True,
                "blockingCount": 0,
                "qualityChecklistStatus": "ready-for-closeout",
                "knowledgeGateSummary": {"state": "pass", "openItemCount": 0, "violationCount": 0},
            },
        ),
        patch.object(
            InProcessARBridge,
            "curator_coherence",
            side_effect=[
                {
                    "ok": True,
                    "state": "prepared",
                    "preparedBindingDigest": "dig-r100",
                    "candidatesPath": coh_file.as_posix(),
                    "candidateCount": 0,
                },
                {"ok": True, "state": "published"},
                {"ok": True, "state": "valid", "closeoutReady": True},
            ],
        ),
        patch.object(InProcessARBridge, "route_index_refresh", return_value={"ok": True}),
        patch.object(
            InProcessARBridge,
            "knowledge_integrity_check",
            return_value={"ok": True, "refusalCount": 0, "reportCount": 0, "violations": []},
        ),
    ):
        res_ok = run_scoped_review_repair(
            cfg, repair_verdict_path=vj_r, expected_verdict_sha256=vs_r, backend=pass_backend
        )
    tc.assertTrue(res_ok.ok)
    tc.assertEqual(res_ok.counts["itemReasks"], 1)


def _assert_full_scoped_repair(
    tc: unittest.TestCase,
    root: Path,
    cfg: PipelineConfig,
    verdict: tuple[Path, str],
    mem_tree: str,
) -> None:
    verdict_json, verdict_sha = verdict
    mem_root = cfg.memory_root
    candidates_json = root / "coh_candidates.json"
    candidates_json.write_text(json.dumps({"candidates": []}), encoding="utf-8")

    def _fake_write_handoff(
        self_bridge: Any, handoff_path: Path, *, commit: bool = True
    ) -> dict[str, Any]:
        del self_bridge
        if commit:
            hist_dir = mem_root / "knowledge" / "history"
            hist_dir.mkdir(parents=True, exist_ok=True)
            (hist_dir / "261210-DM-L1.json").write_text(
                handoff_path.read_text(encoding="utf-8"), encoding="utf-8"
            )
        return {"ok": True, "state": "written"}

    preexisting_debt = {
        "rule": "R22.3",
        "path": "onboarding/old.json",
        "subject": "old",
        "message": "debt",
    }
    full_backend = build_full_repair_backend(include_bad_first_card=True)
    with (
        patch.object(
            InProcessARBridge,
            "citation_fix",
            return_value={
                "ok": True,
                "refused": [],
                "unresolvedTargets": [],
                "unreadableSidecars": [],
            },
        ),
        patch.object(InProcessARBridge, "route_index_refresh", return_value={"ok": True}),
        patch.object(InProcessARBridge, "write_handoff", new=_fake_write_handoff),
        patch.object(
            InProcessARBridge,
            "memory_quality_check",
            return_value={
                "ok": True,
                "blockingCount": 0,
                "qualityChecklistStatus": "ready-for-closeout",
                "knowledgeGateSummary": {"state": "pass", "openItemCount": 0, "violationCount": 0},
            },
        ),
        patch.object(
            InProcessARBridge,
            "curator_coherence",
            side_effect=[
                {
                    "ok": True,
                    "state": "prepared",
                    "preparedBindingDigest": "dig-1",
                    "candidatesPath": candidates_json.as_posix(),
                },
                {"ok": True, "state": "published"},
                {"ok": True, "state": "valid", "closeoutReady": True},
            ],
        ),
        patch.object(
            InProcessARBridge,
            "knowledge_integrity_check",
            return_value={
                "ok": True,
                "state": "reported",
                "refusalCount": 0,
                "reportCount": 1,
                "violations": [preexisting_debt],
            },
        ),
    ):
        res = run_scoped_review_repair(
            cfg,
            repair_verdict_path=verdict_json,
            expected_verdict_sha256=verdict_sha,
            backend=full_backend,
        )
    tc.assertTrue(res.ok, res.detail)
    tc.assertEqual(res.stop_reason, "completed")
    tc.assertEqual(res.counts.get("itemReasks"), 1)
    tc.assertEqual(res.phases["knowledge_integrity_check"]["newReportCount"], 0)
    prov_doc = json.loads(Path(res.provenance_path).read_text(encoding="utf-8"))
    next_ckpt = load_post_mqc_checkpoint(Path(res.checkpoint_path))
    logged_ids = set(next_ckpt.logged_call_ids)
    # Cross-round call_id uniqueness: preserves R1 (call-001, call-002) AND R2 (r2-call-0001..0004)
    tc.assertTrue({"call-001", "call-002"}.issubset(logged_ids))
    r2_ids = [cid for cid in logged_ids if cid.startswith("r2-call-")]
    tc.assertEqual(len(r2_ids), 4)
    inv_flips = [f for f in prov_doc["dispositionFlips"] if f["subject"] == "INV-AAA111"]
    dpd_flips = [f for f in prov_doc["dispositionFlips"] if f["subject"] == "DPD-DOC111"]
    tc.assertEqual(len(inv_flips), 1)
    tc.assertTrue(inv_flips[0]["trigger"].startswith("reviewer_finding:MF-2:"))
    tc.assertEqual(dpd_flips[0]["afterDisposition"], "deferred")
    tc.assertEqual(next_ckpt.round_num, 2)
    tc.assertNotEqual(next_ckpt.memory_tree_id, mem_tree)


def _assert_worktree_dotgit_rollback(case: unittest.TestCase, root: Path) -> None:
    wt_root = root / "worktree_dotgit_rollback"
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_git_file = wt_root / ".git"
    wt_git_file.write_text("gitdir: /tmp/fake-worktree-gitdir\n", encoding="utf-8")
    (wt_root / "a.md").write_text("v1\n", encoding="utf-8")
    wt_snap = capture_memory_bytes_snapshot(wt_root)
    (wt_root / "a.md").write_text("v2\n", encoding="utf-8")
    (wt_root / "extra.md").write_text("stray\n", encoding="utf-8")
    restore_memory_bytes_snapshot(wt_root, wt_snap)
    case.assertTrue(wt_git_file.is_file())
    case.assertEqual(wt_git_file.read_text(encoding="utf-8"), "gitdir: /tmp/fake-worktree-gitdir\n")
    case.assertEqual((wt_root / "a.md").read_text(encoding="utf-8"), "v1\n")
    case.assertFalse((wt_root / "extra.md").exists())


def _assert_inprocess_kic_real_and_refused(
    tc: unittest.TestCase,
    root: Path,
    contract_path: Path,
    cfg: PipelineConfig,
) -> None:
    with tc.subTest("unmocked InProcessARBridge.knowledge_integrity_check valid and base-less"):
        bridge = InProcessARBridge(cfg)
        kic_with_base = bridge.knowledge_integrity_check()
        tc.assertTrue(kic_with_base["ok"])
        tc.assertEqual((kic_with_base["state"], kic_with_base["refusalCount"]), ("reported", 0))
        tc.assertEqual(kic_with_base["violations"], [])
        tc.assertEqual(bridge.stats.call_counts.get("knowledge_integrity_check"), 1)
        no_base_contract = root / "contract-no-base.md"
        no_base_contract.write_text(
            "\n".join(
                ln
                for ln in contract_path.read_text(encoding="utf-8").splitlines()
                if "memory base commit" not in ln.lower()
            )
            + "\n",
            encoding="utf-8",
        )
        no_base_cfg = PipelineConfig(
            contract_path=no_base_contract,
            code_root=cfg.code_root,
            memory_root=cfg.memory_root,
            out_dir=root / "kic-no-base",
            config_path=cfg.config_path,
            ar=cfg.ar,
        )
        kic_no_base = InProcessARBridge(no_base_cfg).knowledge_integrity_check()
        tc.assertTrue(kic_no_base["ok"])
        tc.assertEqual((kic_no_base["state"], kic_no_base["refusalCount"]), ("reported", 0))
    with tc.subTest("unmocked InProcessARBridge.knowledge_integrity_check refused path"):
        bad_cfg = PipelineConfig(
            contract_path=cfg.contract_path,
            code_root=cfg.code_root,
            memory_root=root / "missing-memory-root",
            out_dir=root / "kic-bad",
            config_path=cfg.config_path,
            ar=cfg.ar,
        )
        refused = InProcessARBridge(bad_cfg).knowledge_integrity_check()
        tc.assertFalse(refused["ok"])
        tc.assertEqual(
            (refused["state"], refused["refusalCount"], refused["reportCount"]), ("refused", 1, 0)
        )
        tc.assertEqual(refused["violations"], [])
        tc.assertTrue(refused["detail"])


class CurationPipelineScopedRepairTests(unittest.TestCase):
    def test_exact_word_boundary_verdict_scoping_and_confinement_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _cfg, _ref, contract, _task_dir = build_leaf_world(root)
            assert contract.memory_worktree is not None

            with self.subTest(
                "< 8KB verdict excludes passed targets, handles MF-1 vs MF-10 & distinct subjects"
            ):
                verdict_md = root / "short_verdict.md"
                verdict_md.write_text(
                    "# Memory Review — Round 1\n\n"
                    "## Passed checks\n"
                    "- INV-BBB222 verified clean; DPD-OLD999 clean; onboarding/src/other.py.md clean.\n\n"
                    "## Findings\n"
                    "- MF-10 (closed): Fix INV-CCC333 and onboarding/src/other.py.md.\n"
                    "- MF-1: Update onboarding/src/app.py.md card prose.\n"
                    "- MF-2: Re-evaluate INV-AAA111 and defer DPD-DOC111.\n",
                    encoding="utf-8",
                )
                spec = RepairVerdictSpec(
                    review_round=1,
                    repair_round=2,
                    expected_memory_tree="a" * 40,
                    expected_code_tree="b" * 40,
                    checkpoint_path=root / CHECKPOINT_FILENAME,
                    verdict_ref="short_verdict.md",
                    verdict_file_path=verdict_md,
                    remaining_finding_ids=("MF-1", "MF-2"),
                    sealed_findings=(
                        SealedFindingSpec("MF-1", "Update onboarding/src/app.py.md"),
                        SealedFindingSpec("MF-2", "Re-evaluate INV-AAA111 and defer DPD-DOC111"),
                    ),
                )
                scope = derive_repair_target_scope(contract.memory_worktree, spec)
                self.assertEqual(scope.allowed_cards, frozenset({"onboarding/src/app.py.md"}))
                self.assertIn("INV-AAA111", scope.allowed_record_ids)
                self.assertIn("DPD-DOC111", scope.allowed_record_ids)
                # Passed targets & MF-10 prefix collision MUST stay excluded!
                for forbidden in ("INV-BBB222", "INV-CCC333", "DPD-OLD999"):
                    self.assertNotIn(forbidden, scope.allowed_record_ids)
                self.assertNotIn("onboarding/src/other.py.md", scope.allowed_cards)
                self.assertEqual(scope.allowed_rejudgment_subjects, {"INV-AAA111": "MF-2"})
                self.assertEqual(scope.allowed_record_findings["DPD-DOC111"], "MF-2")

            with self.subTest(
                "unrelated verdict file rejected; card-only MF-1 skips knowledge repair"
            ):
                unrelated = root / "unrelated.md"
                unrelated.write_text(
                    "# Unrelated report\nNo findings mentioned here.\n", encoding="utf-8"
                )
                with self.assertRaises(HarnessAbort) as abort:
                    derive_repair_target_scope(
                        contract.memory_worktree,
                        RepairVerdictSpec(
                            review_round=1,
                            repair_round=2,
                            expected_memory_tree="a" * 40,
                            expected_code_tree="b" * 40,
                            checkpoint_path=root / CHECKPOINT_FILENAME,
                            verdict_ref="unrelated.md",
                            verdict_file_path=unrelated,
                            remaining_finding_ids=("MF-1",),
                            sealed_findings=(
                                SealedFindingSpec("MF-1", "Check onboarding/src/app.py.md"),
                            ),
                        ),
                    )
                self.assertEqual(abort.exception.stop_reason, StopReason.REPAIR_TARGET_VIOLATION)

                card_only_md = root / "card_only.md"
                card_only_md.write_text(
                    "# Memory Review Verdict: BLOCK\n- MF-1: check app.py.md\n", encoding="utf-8"
                )
                card_scope = derive_repair_target_scope(
                    contract.memory_worktree,
                    RepairVerdictSpec(
                        review_round=1,
                        repair_round=2,
                        expected_memory_tree="a" * 40,
                        expected_code_tree="b" * 40,
                        checkpoint_path=root / CHECKPOINT_FILENAME,
                        verdict_ref="card_only.md",
                        verdict_file_path=card_only_md,
                        remaining_finding_ids=("MF-1",),
                        sealed_findings=(
                            SealedFindingSpec("MF-1", "Check onboarding/src/app.py.md"),
                        ),
                    ),
                )
                self.assertFalse(card_scope.needs_knowledge_repair)
                self.assertTrue(
                    _check_scoped_record_errors(
                        {"upsert_records": [{"kind": "onboarding", "id": "onboarding:src/app.py"}]}
                    )
                )

            with self.subTest(
                "patch confinement checks remove_entry_ids, empty targets, dual keys & merged work"
            ):
                draft_entries = [
                    {"id": "ENT-AAA", "invariant_id": "INV-AAA111"},
                    {"id": "ENT-BBB", "invariant_id": "INV-BBB222"},
                ]
                bad_patch = {
                    "upsert_entries": [{}],
                    "upsert_records": [
                        {"id": "INV-AAA111", "key": "INV-BBB222", "kind": "invariant"}
                    ],
                    "remove_entry_ids": ["ENT-BBB", ""],
                    "remove_record_keys": [""],
                }
                violations = check_patch_target_confinement(
                    bad_patch, scope, draft_entries=draft_entries
                )
                self.assertGreaterEqual(len(violations), 5)
                merged_bad = check_merged_work_confinement(
                    [], [{"id": "INV-BBB222", "kind": "invariant"}], [], scope
                )
                self.assertEqual(len(merged_bad), 1)

            with self.subTest(
                "diff confinement allows own-leaf history & .json sidecar, blocks foreign leaf history"
            ):
                pre = snapshot_memory_files(contract.memory_worktree)
                (contract.memory_worktree / "onboarding/src/app.py.json").write_text(
                    '{"path":"src/app.py"}\n', encoding="utf-8"
                )
                hist = contract.memory_worktree / "knowledge/history"
                hist.mkdir(parents=True, exist_ok=True)
                (hist / "261210-DM-L1.json").write_text("{}\n", encoding="utf-8")
                self.assertEqual(
                    verify_memory_diff_confinement(
                        contract.memory_worktree, pre, scope, leaf_id="261210-DM-L1"
                    ),
                    [],
                )
                # Editing ANOTHER task's history file OR an unrelated onboarding .json mentioning an allowed ID must fail!
                (hist / "261210-OTHER-L9.json").write_text('{"tampered": true}\n', encoding="utf-8")
                (contract.memory_worktree / "onboarding/src/other.py.json").write_text(
                    '{"path":"src/other.py","note":"mentions INV-AAA111"}\n', encoding="utf-8"
                )
                off = verify_memory_diff_confinement(
                    contract.memory_worktree, pre, scope, leaf_id="261210-DM-L1"
                )
                self.assertEqual(
                    off,
                    ["knowledge/history/261210-OTHER-L9.json", "onboarding/src/other.py.json"],
                )
                (root / "bad_verdict.json").write_text('{"schema": "wrong"}', encoding="utf-8")
                with self.assertRaises(HarnessAbort):
                    load_repair_verdict_spec(root / "bad_verdict.json")

            with self.subTest(
                "scoped reask formatting preserves where, entry ID, field shapes, and observed kind"
            ):
                _assert_scoped_reask_formatting(self)

    def test_scoped_repair_rollback_kic_delta_merged_confinement_and_renewal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, _ref, contract, task_dir = build_leaf_world(root)
            assert contract.memory_worktree is not None
            ckpt_path, code_tree, mem_tree = sample_checkpoint(contract, root / "round-1")
            verdict_json, verdict_sha = write_repair_verdict_fixture(
                root, ckpt_path, code_tree, mem_tree, task_dir
            )
            cfg = PipelineConfig(
                contract_path=contract.contract_path,
                code_root=contract.code_worktree,
                memory_root=contract.memory_worktree,
                out_dir=root / "round-2",
                config_path=config.config_path,
                ar=PipelineARSettings(
                    repo_id="demo-repo", coordination_root=config.coordination_root
                ),
            )
            _assert_inprocess_kic_real_and_refused(self, root, contract.contract_path, cfg)

            with self.subTest(
                "mutated verdict digest & stale canonical round fail closed with CHECKPOINT_DRIFT"
            ):
                res_bad_sha = run_scoped_review_repair(
                    cfg,
                    repair_verdict_path=verdict_json,
                    expected_verdict_sha256="0" * 64,
                    backend=ScriptedBackend([]),
                )
                self.assertEqual(res_bad_sha.stop_reason, "checkpoint_drift")

            with self.subTest(
                "real .json sidecar edit + merged off-target record + KIC new report all roll back byte-for-byte"
            ):
                sidecar = contract.memory_worktree / "onboarding/src/app.py.json"
                sidecar.write_text('{"path":"src/app.py","v":1}\n', encoding="utf-8")
                # Rebuild checkpoint on memory tree containing real sidecar
                ckpt_path, code_tree, mem_tree = sample_checkpoint(contract, root / "round-1-sc")
                verdict_json, verdict_sha = write_repair_verdict_fixture(
                    root, ckpt_path, code_tree, mem_tree, task_dir
                )
                orig_sidecar_bytes = sidecar.read_bytes()
                _assert_worktree_dotgit_rollback(self, root)

                def _mutate_sidecar_citation_fix(*_a: Any, **_kw: Any) -> dict[str, Any]:
                    sidecar.write_text('{"path":"src/app.py","v":2}\n', encoding="utf-8")
                    return {
                        "ok": True,
                        "refused": [],
                        "unresolvedTargets": [],
                        "unreadableSidecars": [],
                    }

                # Case A: stage3_rejudge emits an extra well-formed off-target record -> blocked before commit & rolled back!
                with (
                    patch.object(
                        InProcessARBridge, "citation_fix", side_effect=_mutate_sidecar_citation_fix
                    ),
                    patch.object(
                        InProcessARBridge,
                        "knowledge_integrity_check",
                        return_value={
                            "ok": True,
                            "refusalCount": 0,
                            "reportCount": 0,
                            "violations": [],
                        },
                    ),
                    patch(
                        "agents_remember.application.curation_pipeline.stage3_review_repair._execute_rejudgments",
                        return_value=(
                            [
                                {
                                    "subject": "INV-AAA111",
                                    "disposition": "changed",
                                    "effect": "clarify",
                                    "reason": "ok",
                                }
                            ],
                            [
                                {
                                    "id": "INV-BBB222",
                                    "kind": "invariant",
                                    "fields": {"statement": "sneaky"},
                                }
                            ],
                            [],
                        ),
                    ),
                ):
                    res_off = run_scoped_review_repair(
                        cfg,
                        repair_verdict_path=verdict_json,
                        expected_verdict_sha256=verdict_sha,
                        backend=build_full_repair_backend(),
                    )
                self.assertEqual(res_off.stop_reason, "repair_target_violation")
                self.assertEqual(capture_live_tree(contract.memory_worktree), mem_tree)
                self.assertEqual(sidecar.read_bytes(), orig_sidecar_bytes)

                # Case B: post-repair KIC introduces 1 NEW report-only violation -> fails closed & rolls back byte-for-byte!
                cand_json = root / "coh_kic.json"
                cand_json.write_text('{"candidates": []}', encoding="utf-8")
                with (
                    patch.object(
                        InProcessARBridge, "citation_fix", side_effect=_mutate_sidecar_citation_fix
                    ),
                    patch.object(
                        InProcessARBridge, "route_index_refresh", return_value={"ok": True}
                    ),
                    patch.object(
                        InProcessARBridge,
                        "write_handoff",
                        return_value={"ok": True, "state": "written"},
                    ),
                    patch.object(
                        InProcessARBridge,
                        "memory_quality_check",
                        return_value={
                            "ok": True,
                            "blockingCount": 0,
                            "qualityChecklistStatus": "ready-for-closeout",
                        },
                    ),
                    patch.object(
                        InProcessARBridge,
                        "curator_coherence",
                        side_effect=[
                            {
                                "ok": True,
                                "state": "prepared",
                                "preparedBindingDigest": "d",
                                "candidatesPath": cand_json.as_posix(),
                            },
                            {"ok": True, "state": "published"},
                            {"ok": True, "state": "valid", "closeoutReady": True},
                        ],
                    ),
                    patch.object(
                        InProcessARBridge,
                        "knowledge_integrity_check",
                        side_effect=[
                            {
                                "ok": True,
                                "refusalCount": 0,
                                "reportCount": 1,
                                "violations": [
                                    {
                                        "rule": "R99",
                                        "path": "onboarding/src/app.py.json",
                                        "field": "references.0.targets.0",
                                        "message": "same msg",
                                    }
                                ],
                            },
                            {
                                "ok": True,
                                "refusalCount": 0,
                                "reportCount": 2,
                                "violations": [
                                    {
                                        "rule": "R99",
                                        "path": "onboarding/src/app.py.json",
                                        "field": "references.0.targets.0",
                                        "message": "same msg",
                                    },
                                    {
                                        "rule": "R99",
                                        "path": "onboarding/src/app.py.json",
                                        "field": "references.1.targets.0",
                                        "message": "same msg",
                                    },
                                ],
                            },
                        ],
                    ),
                ):
                    res_kic = run_scoped_review_repair(
                        cfg,
                        repair_verdict_path=verdict_json,
                        expected_verdict_sha256=verdict_sha,
                        backend=build_full_repair_backend(),
                    )
                self.assertFalse(res_kic.ok)
                self.assertEqual(res_kic.phases["knowledge_integrity_check"]["newReportCount"], 1)
                self.assertEqual(capture_live_tree(contract.memory_worktree), mem_tree)
                self.assertEqual(sidecar.read_bytes(), orig_sidecar_bytes)

            with self.subTest("zero net progress fails closed with repair_no_progress"):
                noop_backend = ScriptedBackend(
                    [
                        {"items": [{"id": "onboarding/src/app.py.md", "action": "keep"}]},
                        {"upsert_entries": [], "upsert_records": [], "upsert_history": []},
                    ]
                )
                with (
                    patch.object(
                        InProcessARBridge, "route_index_refresh", return_value={"ok": True}
                    ),
                    patch.object(
                        InProcessARBridge,
                        "knowledge_integrity_check",
                        return_value={
                            "ok": True,
                            "refusalCount": 0,
                            "reportCount": 0,
                            "violations": [],
                        },
                    ),
                ):
                    res = run_scoped_review_repair(
                        cfg,
                        repair_verdict_path=verdict_json,
                        expected_verdict_sha256=verdict_sha,
                        backend=noop_backend,
                    )
                self.assertEqual(res.stop_reason, "repair_no_progress")
                self.assertTrue(noop_backend.closed)

            with self.subTest(
                "full 3-class repair + 1-shot card re-ask + r2-call-* provenance + KIC delta 0 new"
            ):
                _assert_full_scoped_repair(self, root, cfg, (verdict_json, verdict_sha), mem_tree)

            with self.subTest(
                "scoped knowledge reask carries where/entry/example and terminal failure uses attempt 2"
            ):
                _assert_scoped_reask_roundtrip(self, root, cfg, contract, task_dir)

    def test_execute_receipt_repair_and_failed_r2_preserves_prior_rounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, task_ref, contract, task_dir = build_leaf_world(root)
            ckpt_path, code_tree, mem_tree = sample_checkpoint(contract, root / "round-1")
            verdict_json, verdict_sha = write_repair_verdict_fixture(
                root, ckpt_path, code_tree, mem_tree, task_dir
            )
            rec_path, report_path, base_rec, settings_stub = make_repair_receipt_fixture(
                root, (config, task_ref, contract), (verdict_json, verdict_sha), mem_tree
            )
            with self.subTest("failed R2+ preserves ## Prior Rounds in cumulative report"):
                rec_path.write_text(json.dumps(base_rec), encoding="utf-8")
                failed_res = SimpleNamespace(
                    ok=False,
                    state="stopped",
                    stop_reason="repair_no_progress",
                    detail="Zero net progress.",
                    computation_ok=False,
                    evidence_flushed=True,
                    inner_seats_archived=True,
                    checkpoint_path="",
                    out_dir=(root / "round-2").as_posix(),
                    counts={"repairRound": 2},
                )
                with (
                    patch(
                        "agents_remember.cli.curate_execution.load_agentic_settings",
                        return_value=settings_stub,
                    ),
                    patch(
                        "agents_remember.cli.curate_execution.build_backend",
                        return_value=ScriptedBackend([]),
                    ),
                    patch(
                        "agents_remember.cli.curate_execution.run_scoped_review_repair",
                        return_value=failed_res,
                    ),
                ):
                    rc = execute_pipeline_receipt(rec_path, repair_verdict_path=verdict_json)
                self.assertEqual(rc, 1)
                self.assertIn("## Prior Rounds", report_path.read_text(encoding="utf-8"))

            with self.subTest(
                "completed R2 forwards expected_verdict_sha256 and updates cumulative report"
            ):
                rec_path.write_text(json.dumps(base_rec), encoding="utf-8")
                ok_res = SimpleNamespace(
                    ok=True,
                    state="completed",
                    stop_reason="completed",
                    detail="Repaired MF-1.",
                    computation_ok=True,
                    evidence_flushed=True,
                    inner_seats_archived=True,
                    checkpoint_path=ckpt_path.as_posix(),
                    out_dir=(root / "round-2").as_posix(),
                    counts={"repairRound": 2},
                )
                with (
                    patch(
                        "agents_remember.cli.curate_execution.load_agentic_settings",
                        return_value=settings_stub,
                    ),
                    patch(
                        "agents_remember.cli.curate_execution.build_backend",
                        return_value=ScriptedBackend([]),
                    ),
                    patch(
                        "agents_remember.cli.curate_execution.run_scoped_review_repair",
                        return_value=ok_res,
                    ) as mock_repair,
                    patch(
                        "agents_remember.cli.curate_execution.deliver_candidate_to_reviewer",
                        return_value={
                            "handoffDelivered": True,
                            "deliveryState": "delivered",
                            "pendingDelivery": None,
                        },
                    ),
                ):
                    rc = execute_pipeline_receipt(rec_path, repair_verdict_path=verdict_json)
                self.assertEqual(rc, 0)
                self.assertEqual(
                    mock_repair.call_args.kwargs["expected_verdict_sha256"], verdict_sha
                )
                text = report_path.read_text(encoding="utf-8")
                self.assertIn("## Prior Rounds", text)
                self.assertIn("Post-MQC checkpoint", text)
