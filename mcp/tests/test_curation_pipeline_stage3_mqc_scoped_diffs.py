"""Unit tests for Stage 3 pre-coherence KIC, typed validation problems, ROW binding, and scoped diffs."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast

from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.config import HarnessAbort, StopReason
from agents_remember.application.curation_pipeline.draft import (
    CallOrigin,
    EmittedBatch,
    HandoffDraft,
    ProvenanceLedger,
    apply_repair_patch,
    register_emitted,
)
from agents_remember.application.curation_pipeline.prompts import build_stage3_repair_prompt
from agents_remember.application.curation_pipeline.repair import scoped_repair
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.curation_pipeline.stage3 import mqc as stage3_mqc
from agents_remember.application.curation_pipeline.stage3 import rejudge as stage3_rejudge
from agents_remember.application.curation_pipeline.stage3.publish import Stage3Inputs, run_stage3
from agents_remember.models.curation_pipeline import RepairDirective
from curation_pipeline_test_support import (
    _make_cfg,
    _make_stage0,
    _ScriptedBackend,
    _StubBridge,
)


def _ok_call(call_id: str) -> Any:
    return type(
        "_C", (), {"call_id": call_id, "ok": True, "to_document": lambda self: {"callId": call_id}}
    )()


def _scoped_diff_field_cases() -> tuple[tuple[dict[str, Any], tuple[str, ...]], ...]:
    return (
        ({"id": "REC-1", "target": [{"path": "pkg_b/core.py"}], "statement": "pkg_a/core.py"}, ()),
        ({"id": "WKN-1", "anchor": {"path": "pkg_b/core.py"}, "statement": "pkg_a/core.py"}, ()),
        (
            {
                "id": "DPD-1",
                "stands_on": [{"kind": "anchor", "anchor": {"path": "pkg_b/core.py"}}],
                "statement": "pkg_a/core.py",
            },
            (),
        ),
        ({"id": "DPD-2", "document": "pkg_b/core.py", "statement": "pkg_a/core.py"}, ()),
        ({"id": "FAM-1", "routes": ["pkg_b"], "guarantee": "pkg_a/core.py"}, ()),
        (
            {
                "id": "DEC-1",
                "links": [{"relation": "explains", "target": {"path": "pkg_b/core.py"}}],
                "context": "pkg_a/core.py",
            },
            (),
        ),
        (
            {
                "id": "DEC-2",
                "links": [{"relation": "explains", "target": "route:pkg_b"}],
                "context": "pkg_a/core.py",
            },
            (),
        ),
        (
            {
                "id": "DEC-3",
                "links": [{"relation": "explains", "target": "INV-PATH"}],
                "context": "pkg_a/core.py",
            },
            (),
        ),
        ({}, ("onboarding:pkg_b/core.py",)),
    )


class Stage3MqcScopedDiffsTests(unittest.TestCase):
    """Focused proofs for pre-coherence KIC, typed validation problems, ROW binding, and scoped diffs."""

    def test_pre_coherence_kic_typed_problems_row_binding_and_scoped_diffs(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            self._assert_stage3_pre_coherence_kic_gate(Path(raw))
        self._assert_typed_validation_dedup()
        self._assert_typed_validation_report_only_filter()
        with tempfile.TemporaryDirectory() as raw:
            self._assert_native_row_id_to_subject_binding(Path(raw))
        with tempfile.TemporaryDirectory() as raw:
            self._assert_structured_scoped_diffs_fields(Path(raw))
            self._assert_structured_scoped_diffs_same_basename(Path(raw))
        self._assert_new_invariant_repair_without_invariant_id()

    def _make_kic_ctx(
        self, tmp_path: Path, cands_file: Path, kic_reply: dict[str, Any]
    ) -> tuple[Stage3Inputs, _StubBridge]:
        cfg = _make_cfg(tmp_path)
        br = _StubBridge(
            memory_root=cfg.memory_root,
            code_root=cfg.code_root,
            write_replies=[{"ok": True, "state": "planned"}, {"ok": True, "state": "written"}],
            kic_replies=[kic_reply],
            coherence_replies=[
                {
                    "ok": True,
                    "state": "prepared",
                    "preparedBindingDigest": "dk1",
                    "candidatesPath": str(cands_file),
                },
                {"ok": True, "state": "published"},
                {"ok": True, "state": "valid", "closeoutReady": True},
            ],
        )
        cl = BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys")
        cl.calls.append(_ok_call("call-0001"))
        dr, pr = HandoffDraft(), ProvenanceLedger()
        register_emitted(
            dr,
            pr,
            EmittedBatch(
                history_rows=[{"subject": "INV-1", "disposition": "no_impact", "reason": "ok"}]
            ),
            CallOrigin("call-0001", "stage2a_invariants", "sha"),
        )
        ctx = Stage3Inputs(
            cfg, _make_stage0(), Stage1Result(), Stage2Result(), cast(Any, br), cl, dr, pr
        )
        return ctx, br

    def _assert_stage3_pre_coherence_kic_gate(self, tmp_path: Path) -> None:
        cands_file = tmp_path / "kic_cands.json"
        cands_file.write_text('{"candidates": []}', encoding="utf-8")
        ctx_ok, br_ok = self._make_kic_ctx(
            tmp_path,
            cands_file,
            {
                "ok": True,
                "state": "reported",
                "refusalCount": 0,
                "reportCount": 2,
                "violations": [{"rule": "R22.3", "severity": "report", "message": "carried debt"}],
            },
        )
        res_ok = run_stage3(ctx_ok)
        self.assertEqual(res_ok.kic["reportCount"], 2)
        self.assertTrue(res_ok.coherence_validate["closeoutReady"])
        names = [n for n, _ in br_ok.calls]
        self.assertLess(
            names.index("memory_quality_check"), names.index("knowledge_integrity_check")
        )
        self.assertLess(names.index("knowledge_integrity_check"), names.index("curator_coherence"))
        for bad_kic in (
            {
                "ok": False,
                "state": "reported",
                "refusalCount": 1,
                "reportCount": 0,
                "violations": [{"rule": "R80.7", "severity": "refusal", "message": "bad overview"}],
            },
            {
                "ok": True,
                "state": "reported",
                "refusalCount": 1,
                "reportCount": 0,
                "violations": [],
            },
        ):
            ctx_bad, br_bad = self._make_kic_ctx(tmp_path, cands_file, bad_kic)
            with self.assertRaises(HarnessAbort) as err:
                run_stage3(ctx_bad)
            self.assertIs(err.exception.stop_reason, StopReason.GATE_FAILED)
            self.assertNotIn("curator_coherence", [n for n, _ in br_bad.calls])

    def _assert_typed_validation_dedup(self) -> None:
        typed_only = {
            "validationProblems": [
                {
                    "code": "write_refused",
                    "where_section": "history",
                    "where_index": 2,
                    "where_field": "disposition",
                    "target_id": "INV-999999",
                    "observed_kind": "str",
                    "message": "opaque wording without subject token",
                    "where": "history[2]",
                }
            ]
        }
        self.assertEqual(
            stage3_rejudge._extract_reply_problems(typed_only), typed_only["validationProblems"]
        )
        combined = {
            "validationProblems": [
                {
                    "code": "handoff-validation-problem",
                    "where_section": "entries",
                    "where_index": 1,
                    "where_field": "target",
                    "target_id": "ENT-1",
                    "observed_kind": "dict",
                    "message": "opaque wording",
                },
                {
                    "code": "handoff-validation-problem",
                    "where_section": "entries",
                    "where_index": 2,
                    "where_field": "target",
                    "target_id": "ENT-2",
                    "observed_kind": "str",
                    "message": "opaque wording",
                },
                {
                    "code": "R10",
                    "where_section": "history",
                    "where_field": "disposition",
                    "target_id": "knowledge/history/L1.json",
                    "message": "viol msg",
                },
            ],
            "problems": [
                {"where": "entries[1] (ENT-1)", "message": "opaque wording"},
                {"where": "entries[2] (ENT-2)", "message": "opaque wording"},
                {"where": "history[3]", "message": "extra legacy problem"},
            ],
            "violations": [
                {
                    "rule": "R10",
                    "path": "knowledge/history/L1.json",
                    "field": "disposition",
                    "message": "viol msg",
                }
            ],
        }
        extracted = stage3_rejudge._extract_reply_problems(combined)
        self.assertEqual(len(extracted), 4)
        self.assertEqual(
            (extracted[0]["target_id"], extracted[0]["observed_kind"]), ("ENT-1", "dict")
        )
        self.assertEqual((extracted[1]["target_id"], extracted[2]["code"]), ("ENT-2", "R10"))
        self.assertEqual(extracted[3], {"where": "history[3]", "message": "extra legacy problem"})

    def _assert_typed_validation_report_only_filter(self) -> None:
        ro_reply = {
            "validationProblems": [
                {
                    "code": "R27.2-new-record",
                    "where_section": "records",
                    "target_id": "knowledge/invariants/INV-5JPHBR-new.json",
                    "message": "new invariant claims guarded_by_test without proof",
                },
                {
                    "code": "R22.3-sidecar-without-markdown",
                    "where_section": "card",
                    "target_id": "onboarding/a.json",
                    "message": "migration debt",
                },
            ],
            "violations": [
                {
                    "rule": "R27.2-new-record",
                    "path": "knowledge/invariants/INV-5JPHBR-new.json",
                    "reportOnly": False,
                    "message": "new invariant claims guarded_by_test without proof",
                },
                {
                    "rule": "R22.3-sidecar-without-markdown",
                    "path": "onboarding/a.json",
                    "reportOnly": True,
                    "message": "migration debt",
                },
            ],
        }
        ro_ext = stage3_rejudge._extract_reply_problems(ro_reply)
        self.assertEqual(len(ro_ext), 1)
        self.assertEqual(ro_ext[0]["code"], "R27.2-new-record")
        dr_new = HandoffDraft(
            entries=[
                {"id": "s2-0001", "invariant_id": "INV-111111"},
                {"id": "s2-0007", "title": "New rule", "proofs": []},
            ]
        )
        sel_new = stage3_mqc._select_affected(dr_new, ro_ext)
        self.assertEqual([e["id"] for e in sel_new["entries"]], ["s2-0007"])

    def _setup_native_row_id_fixture(
        self, tmp_path: Path
    ) -> tuple[Any, scoped_repair.ScopedWorkPlan, str]:
        cfg = _make_cfg(tmp_path)
        hdir = cfg.memory_root / "knowledge" / "history"
        hdir.mkdir(parents=True)
        hunk_subj = "hunk:sha256:" + ("a" * 64)
        (hdir / "261210-GCP-L3.json").write_text(
            json.dumps(
                {
                    "rows": [
                        {
                            "id": "ROW-AAA111",
                            "subject": "onboarding:src/alpha.py",
                            "disposition": "updated",
                            "reason": "old alpha",
                        },
                        {
                            "id": "ROW-BBB222",
                            "subject": hunk_subj,
                            "disposition": "no_invariant",
                            "reason": "old hunk",
                        },
                        {
                            "id": "ROW-CCC333",
                            "subject": "INV-SIBLING",
                            "disposition": "no_impact",
                            "reason": "untouched sibling",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        d1 = RepairDirective(
            action="update_history", target="ROW-AAA111", reason="Clarify alpha onboarding update."
        )
        d2 = RepairDirective(
            action="update_history", target="ROW-BBB222", reason="Explain routine helper hunk."
        )
        verdict = scoped_repair.RepairVerdictSpec(
            review_round=1,
            repair_round=2,
            expected_memory_tree="a" * 40,
            expected_code_tree="b" * 40,
            checkpoint_path=tmp_path / "ckpt.json",
            verdict_ref="v.md",
            verdict_file_path=tmp_path / "v.md",
            remaining_finding_ids=("F-1", "F-2"),
            sealed_findings=(
                scoped_repair.SealedFindingSpec("F-1", "alpha row", (d1,)),
                scoped_repair.SealedFindingSpec("F-2", "hunk row", (d2,)),
            ),
        )
        return cfg, scoped_repair.plan_scoped_repair(cfg.memory_root, verdict), hunk_subj

    def _assert_native_row_id_to_subject_binding(self, tmp_path: Path) -> None:
        cfg, plan, hunk_subj = self._setup_native_row_id_fixture(tmp_path)
        sibling_row = {
            "subject": "INV-SIBLING",
            "disposition": "no_impact",
            "reason": "untouched sibling",
        }
        draft = HandoffDraft(
            history=[
                {
                    "subject": "onboarding:src/alpha.py",
                    "disposition": "updated",
                    "reason": "old alpha",
                },
                {"subject": hunk_subj, "disposition": "no_invariant", "reason": "old hunk"},
                dict(sibling_row),
            ]
        )
        prov = ProvenanceLedger()
        prov.snapshot_baseline_dispositions(draft.to_strict_dict())
        be = _ScriptedBackend(
            replies=[
                {
                    "upsert_history": [
                        {
                            "subject": "onboarding:src/alpha.py",
                            "disposition": "updated",
                            "reason": "Clarify alpha onboarding update.",
                        },
                        {
                            "subject": hunk_subj,
                            "disposition": "no_invariant",
                            "reason": "Explain routine helper hunk.",
                        },
                    ]
                }
            ]
        )
        cl = BatchModelClient(backend=be, system_prompt="sys")
        br = _StubBridge(memory_root=cfg.memory_root, code_root=cfg.code_root)
        sctx = Stage3Inputs(
            cfg, _make_stage0(), Stage1Result(), Stage2Result(), cast(Any, br), cl, draft, prov
        )
        scoped_repair._apply_directives_in_tx(sctx, plan, 2)
        self.assertEqual(len(be.requests), 1)
        prompt = be.requests[0].user_prompt
        sh_ctx = json.loads(
            prompt.split("--- SHARED CONTEXT ---\n", 1)[1].split("\n\nRound:", 1)[0]
        )
        self.assertEqual(
            sh_ctx["row_id_to_subject"],
            {"ROW-AAA111": "onboarding:src/alpha.py", "ROW-BBB222": hunk_subj},
        )
        var_json = prompt.split("--- PROBLEMS & AFFECTED ---\n", 1)[1].strip()
        aff_hist = json.loads(var_json)["affected"]["history"]
        self.assertEqual({r["subject"] for r in aff_hist}, {"onboarding:src/alpha.py", hunk_subj})
        self.assertTrue(all("id" not in r for r in aff_hist))
        by_subj = {h["subject"]: h for h in draft.history}
        self.assertEqual(
            by_subj["onboarding:src/alpha.py"]["reason"], "Clarify alpha onboarding update."
        )
        self.assertEqual(by_subj[hunk_subj]["reason"], "Explain routine helper hunk.")
        self.assertEqual(by_subj["INV-SIBLING"], sibling_row)
        self.assertTrue(all("id" not in h for h in draft.history))

    def _assert_structured_scoped_diffs_fields(self, tmp_path: Path) -> None:
        cfg = _make_cfg(tmp_path)
        file_diffs = {
            "pkg_a/core.py": "+ALPHA_CHANGE\n" + ("+a\n" * 900),
            "pkg_b/core.py": "+BETA_CHANGE\n" + ("+b\n" * 900),
            "pkg_b_extra/core.py": "+EXTRA_CHANGE\n" + ("+e\n" * 900),
        }
        s0 = _make_stage0(
            file_diffs=file_diffs,
            bundle={
                "linkedItems": [
                    {"invariantId": "INV-LINKED", "anchors": [{"path": "pkg_b/core.py"}]}
                ]
            },
        )
        ctx = Stage3Inputs(
            cfg,
            s0,
            Stage1Result(),
            Stage2Result(linked_paths_by_inv={"INV-PATH": ["pkg_b/core.py"]}),
            cast(Any, _StubBridge(memory_root=cfg.memory_root, code_root=cfg.code_root)),
            BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys"),
            HandoffDraft(),
            ProvenanceLedger(),
        )
        rec_a = {
            "id": "INV-PATH",
            "title": "Mentions pkg_a/core.py",
            "statement": "See pkg_a/core.py.",
        }
        rec_z = {"id": "INV-PATH", "title": "Other", "statement": "No filenames."}
        d_a = stage3_rejudge.compact_scoped_diffs(ctx, [rec_a], ["INV-PATH"], budget=2_500)
        d_z = stage3_rejudge.compact_scoped_diffs(ctx, [rec_z], ["INV-PATH"], budget=2_500)
        self.assertEqual((list(d_a), d_a), (["pkg_b/core.py"], d_z))
        d_li = stage3_rejudge.compact_scoped_diffs(
            ctx,
            [{"id": "INV-LINKED", "statement": "Mentions pkg_a/core.py"}],
            ["INV-LINKED"],
            budget=2_500,
        )
        self.assertEqual(list(d_li), ["pkg_b/core.py"])
        for rec, tgts in _scoped_diff_field_cases():
            picked = stage3_rejudge.compact_scoped_diffs(ctx, [rec], tgts, budget=2_500)
            self.assertEqual(list(picked), ["pkg_b/core.py"], f"failed for {rec or tgts}")

    def _assert_structured_scoped_diffs_same_basename(self, tmp_path: Path) -> None:
        cfg = _make_cfg(tmp_path)
        target_p = "mcp/src/agents_remember/worktrees/integration/integration_branch_authority.py"
        multi_diffs = {
            f"a0{i}/integration_branch_authority.py": f"+NOISE_{i}\n" + ("+x\n" * 900)
            for i in range(4)
        }
        multi_diffs[target_p] = "+TARGET_AUTHORITY\n" + ("+t\n" * 400)
        ctx_dec = Stage3Inputs(
            cfg,
            _make_stage0(file_diffs=multi_diffs),
            Stage1Result(),
            Stage2Result(),
            cast(Any, _StubBridge(memory_root=cfg.memory_root, code_root=cfg.code_root)),
            BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys"),
            HandoffDraft(),
            ProvenanceLedger(),
        )
        dec_no_prose = {
            "id": "DEC-F3277N",
            "context": "Unrelated summary text.",
            "links": [
                {"relation": "explains", "target": {"path": target_p, "locator": {"kind": "file"}}}
            ],
        }
        dec_with_prose = {**dec_no_prose, "context": "Mentions a00/integration_branch_authority.py"}
        picked_dec = stage3_rejudge.compact_scoped_diffs(ctx_dec, [dec_no_prose], ["DEC-F3277N"])
        picked_dec_prose = stage3_rejudge.compact_scoped_diffs(
            ctx_dec, [dec_with_prose], ["DEC-F3277N"]
        )
        self.assertEqual(next(iter(picked_dec)), target_p)
        self.assertEqual(picked_dec, picked_dec_prose)

    def _assert_new_invariant_repair_without_invariant_id(self) -> None:
        prompt = build_stage3_repair_prompt(
            stage_label="WRITER REPAIR",
            round_num=1,
            payload={"problems": [], "affected": {}, "context": {}},
        )
        self.assertIn(
            "include `'invariant_id'` ONLY when targeting an existing stored invariant", prompt
        )
        self.assertIn("OMIT `'invariant_id'` when repairing a newly authored entry", prompt)
        draft = HandoffDraft(
            entries=[
                {
                    "id": "s2-0007",
                    "title": "New rule",
                    "statement": "Original.",
                    "scope": {"applicability": "all", "conditions": ["c"], "exclusions": ["e"]},
                    "admission": {
                        "criteria": ["spans_locations", "guarded_by_test"],
                        "justification": "j",
                    },
                    "target": [{"path": "src/a.py", "locator": {"kind": "file"}, "rationale": "r"}],
                    "proofs": [],
                }
            ]
        )
        prov = ProvenanceLedger()
        good_patch = {
            "upsert_entries": [
                {
                    "id": "s2-0007",
                    "title": "New rule",
                    "statement": "Original.",
                    "scope": {"applicability": "all", "conditions": ["c"], "exclusions": ["e"]},
                    "admission": {"criteria": ["spans_locations"], "justification": "j"},
                    "target": [{"path": "src/a.py", "locator": {"kind": "file"}, "rationale": "r"}],
                    "proofs": [],
                }
            ]
        }
        self.assertEqual(stage3_mqc._validate_patch_pre(good_patch, draft), [])
        res_ok = apply_repair_patch(
            draft, good_patch, prov, CallOrigin("call-rep", "stage3_writer_repair", "sha")
        )
        self.assertTrue(res_ok.applied)
        self.assertEqual(draft.entries[0]["admission"]["criteria"], ["spans_locations"])
        bad_patch = {
            "upsert_entries": [{**good_patch["upsert_entries"][0], "invariant_id": "INV-123456"}]
        }
        bad_errs = stage3_mqc._validate_patch_pre(bad_patch, draft)
        self.assertTrue(any("handle_owner_conflict" in e for e in bad_errs), bad_errs)
