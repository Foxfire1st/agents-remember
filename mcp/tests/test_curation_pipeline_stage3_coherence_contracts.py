"""Unit tests for Stage 3 coherence repair contracts, patch handle ownership, and entity truth."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from agents_remember.application.curation_pipeline import ar_bridge
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.config import (
    HarnessAbort,
    PipelineConfig,
    StopReason,
)
from agents_remember.application.curation_pipeline.draft import (
    CallOrigin,
    HandoffDraft,
    ProvenanceItem,
    ProvenanceLedger,
    apply_repair_patch,
)
from agents_remember.application.curation_pipeline.prompts import build_stage3_coherence_prompt
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2 import closure as stage2_closure
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.curation_pipeline.stage3 import coherence as stage3_coherence
from agents_remember.application.curation_pipeline.stage3 import coherence_truth as stage3_ct
from agents_remember.application.curation_pipeline.stage3 import mqc as stage3_mqc
from agents_remember.application.curation_pipeline.stage3 import publish as stage3_publish
from agents_remember.application.curation_pipeline.stage3 import rejudge as stage3_rejudge
from agents_remember.application.curation_pipeline.stage3.publish import Stage3Inputs
from agents_remember.models.curation_pipeline import LLMCallResult, ValidationProblem
from curation_pipeline_test_support import (
    _git_fixture,
    _make_cfg,
    _make_stage0,
    _ScriptedBackend,
)


class Stage3CoherenceContractsTests(unittest.TestCase):
    """Focused proofs for 1-based coherence repair, patch-handle ownership, and entity grounding."""

    def test_one_based_index_coherence_repair_and_patch_ownership(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            self._assert_one_based_index_closure()
            self._assert_publish_coherence_reask_and_digest_prune(tmp)
            self._assert_truth_prose_dir_and_git_fail(tmp)
        self._assert_patch_handle_binding_and_conflict()
        self._assert_patch_cover_ownership_preflight()
        self._assert_exact_offending_and_one_based_history()

    def test_coherence_evidence_refs_and_entity_diff_grounding(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            self._assert_coherence_evidence_ref_validation(Path(raw))
        with tempfile.TemporaryDirectory() as raw:
            self._assert_coherence_entity_deletion_and_diff_grounding(Path(raw))

    def _assert_one_based_index_closure(self) -> None:
        dr = HandoffDraft(
            history=[
                {"subject": "first", "disposition": "moved", "reason": "r1"},
                {"subject": "second", "disposition": "moved", "reason": "r2"},
                {
                    "subject": "hunk:sha256:" + "a" * 64,
                    "disposition": "no_invariant",
                    "reason": "x",
                },
            ]
        )
        self.assertEqual(
            stage2_closure._problem_history_subjects(
                dr, [{"where_index": 1, "where_section": "history", "target_id": "first"}]
            ),
            {"first"},
        )
        self.assertEqual(
            [
                h["subject"]
                for h in stage3_mqc._select_affected(
                    dr, [{"where_index": 1, "where_section": "history"}]
                )["history"]
            ],
            ["first"],
        )
        removed_none = stage2_closure.cleanup_superseded_same_file_hunks(
            dr,
            {"problems": [{"where": "entries[1]", "message": "unrelated"}]},
            {"ENT-1"},
            ProvenanceLedger(),
        )
        self.assertEqual(removed_none, [])

    def _assert_publish_coherence_reask_and_digest_prune(self, tmp_path: Path) -> None:
        pub_calls: list[dict[str, Any]] = []

        def _pub(req: dict[str, Any]) -> dict[str, Any]:
            pub_calls.append(req)
            if len(pub_calls) == 1:
                return {
                    "ok": False,
                    "problems": [{"target_id": "a.py", "message": "revise a.py judgment"}],
                }
            return {"ok": True, "state": "published"}

        cand_a = {"sourceFile": "a.py", "onboardingFile": "a.py.md", "classification": "updated"}
        cand_b = {"sourceFile": "b.py", "onboardingFile": "b.py.md", "classification": "updated"}
        j_a_old = {
            **cand_a,
            "disposition": "reconciled",
            "rationale": "rejected rationale",
            "evidenceRef": "code:a.py",
        }
        j_b_ok = {
            **cand_b,
            "disposition": "reconciled",
            "rationale": "accepted sibling",
            "evidenceRef": "code:b.py",
        }
        be_rep = _ScriptedBackend(
            replies=[
                {
                    "judgments": [
                        {
                            **cand_a,
                            "disposition": "reconciled",
                            "rationale": "corrected rationale",
                            "evidenceRef": "code:a_new.py",
                        },
                        {
                            **cand_b,
                            "disposition": "reconciled",
                            "rationale": "SHOULD NOT OVERWRITE",
                            "evidenceRef": "code:b.py",
                        },
                    ]
                }
            ]
        )
        ctx_p = Stage3Inputs(
            cfg=_make_cfg(tmp_path),
            stage0=_make_stage0(),
            stage1=Stage1Result(),
            stage2=Stage2Result(),
            bridge=cast(Any, SimpleNamespace(curator_coherence=_pub, contract=None)),
            client=BatchModelClient(backend=be_rep, system_prompt="sys"),
            draft=HandoffDraft(),
            provenance=ProvenanceLedger(),
        )
        env_p = stage3_coherence._CoherenceEnv(
            changed_mem=[],
            summaries={},
            attempt_round=1,
            judged_evidence_digests={"code:a.py": "old-sha", "code:b.py": "b-sha"},
        )
        stage3_coherence._publish_coherence(ctx_p, env_p, [cand_a, cand_b], [j_a_old, j_b_ok], "b")
        self.assertEqual((len(pub_calls), len(be_rep.requests)), (2, 1))
        self.assertNotEqual(pub_calls[0]["judgments"], pub_calls[1]["judgments"])
        by_src = {j["sourceFile"]: j for j in pub_calls[1]["judgments"]}
        self.assertEqual(by_src["a.py"]["rationale"], "corrected rationale")
        self.assertEqual(by_src["b.py"]["rationale"], "accepted sibling")
        self.assertNotIn("code:a.py", pub_calls[1]["expected_evidence_digests"])

    def _assert_truth_prose_dir_and_git_fail(self, tmp_path: Path) -> None:
        truth_prose = stage3_ct.CoherenceCandidateTruth(
            source_file="src/app.py",
            onboarding_file="onboarding/src/app.py.md",
            card_rel="onboarding/src/app.py.md",
            sidecar_rel="onboarding/src/app.py.json",
            source_exists=True,
            source_status="modified",
            card_md_exists=True,
            card_md_changed=True,
            sidecar_exists=True,
            sidecar_changed=True,
            prose_changed=True,
            card_deleted=False,
        )
        self.assertTrue(truth_prose.prose_changed and truth_prose.card_md_exists)
        (tmp_path / "pkg").mkdir()
        self.assertEqual(
            stage3_ct._source_exists_and_status(tmp_path, "pkg", {"pkg/a.py": "M"}),
            (True, "modified"),
        )
        self.assertEqual(
            stage3_ct._source_exists_and_status(tmp_path, ".", {"pkg/a.py": "M"}),
            (True, "modified"),
        )
        self.assertEqual(
            stage3_ct._source_exists_and_status(tmp_path, "pkg", {}),
            (True, "unchanged"),
        )
        git_fail_dir = tmp_path / "git-fail"
        git_fail_dir.mkdir()
        _git_fixture(git_fail_dir, "init", "-q")
        with self.assertRaises(HarnessAbort) as ab_git:
            stage3_ct._git_name_status(git_fail_dir, "deadbeef")
        self.assertEqual(ab_git.exception.stop_reason, StopReason.SCHEMA_OR_REGISTRY_DRIFT)

    def _sample_inv_entry(self, inv_id: str = "INV-111111") -> dict[str, Any]:
        return {
            "id": "e1",
            "invariant_id": inv_id,
            "keep": ["statement"],
            "target": [
                {
                    "path": "a.py",
                    "locator": {"kind": "file"},
                    "rationale": "Attach.",
                    "role": "enforcement",
                }
            ],
        }

    def _assert_patch_handle_binding_and_conflict(self) -> None:
        alloc = stage2_dtos.LocalHandleAllocator(run_tag="s3")
        ctx = cast(Any, SimpleNamespace(handle_allocator=alloc))
        e_inv1, e_inv2 = self._sample_inv_entry("INV-111111"), self._sample_inv_entry("INV-222222")
        p1 = stage3_mqc._bind_patch_payload(ctx, {"upsert_entries": [e_inv1]}, 1, "b1")
        p1_retry = stage3_mqc._bind_patch_payload(ctx, {"upsert_entries": [e_inv1]}, 1, "b1")
        p2 = stage3_mqc._bind_patch_payload(ctx, {"upsert_entries": [e_inv2]}, 1, "b2")
        self.assertEqual(p1["upsert_entries"][0]["id"], p1_retry["upsert_entries"][0]["id"])
        self.assertNotEqual(p1["upsert_entries"][0]["id"], p2["upsert_entries"][0]["id"])
        bound_e1 = p1["upsert_entries"][0]
        dr_rest = HandoffDraft(
            entries=[bound_e1],
            history=[{"subject": "INV-111111", "covers": [{"handoff": bound_e1["id"]}]}],
        )
        prov_rest = ProvenanceLedger()
        orig1 = CallOrigin("call-1", "stage3_mqc", "sha1")
        prov_rest.record(
            ProvenanceItem("entry", bound_e1["id"], orig1.call_id, orig1.phase, orig1.prompt_sha256)
        )
        restored = stage2_dtos.LocalHandleAllocator.from_draft(dr_rest, state=alloc.to_state())
        conflict_pp = {"upsert_entries": [{**e_inv2, "id": bound_e1["id"]}]}
        pre_conf = stage3_mqc._validate_patch_pre(conflict_pp, dr_rest)
        self.assertTrue(any("handle_owner_conflict" in e for e in pre_conf), pre_conf)
        raw_res = apply_repair_patch(
            dr_rest, conflict_pp, prov_rest, CallOrigin("call-raw", "stage3_mqc", "sharaw")
        )
        self.assertFalse(raw_res.applied)
        self.assertEqual(len(dr_rest.entries), 1)
        bound_conf = stage3_mqc._bind_patch_payload(
            cast(Any, SimpleNamespace(handle_allocator=restored)), conflict_pp, 2, "b2"
        )
        self.assertNotEqual(bound_conf["upsert_entries"][0]["id"], bound_e1["id"])
        ok_res = apply_repair_patch(
            dr_rest, bound_conf, prov_rest, CallOrigin("call-2", "stage3_mqc", "sha2")
        )
        self.assertTrue(ok_res.applied)
        by_id = {e["id"]: e for e in dr_rest.entries}
        self.assertEqual(by_id[bound_e1["id"]]["invariant_id"], "INV-111111")
        self.assertEqual(by_id[bound_conf["upsert_entries"][0]["id"]]["invariant_id"], "INV-222222")
        self.assertEqual(dr_rest.history[0]["covers"], [{"handoff": bound_e1["id"]}])
        e1_prov = next(
            it
            for it in prov_rest.items
            if it.item_kind == "entry" and it.item_key == bound_e1["id"]
        )
        self.assertEqual(e1_prov.source_call_id, "call-1")
        rec_conf = stage3_mqc._validate_patch_pre(
            {"upsert_records": [{"key": bound_e1["id"], "kind": "family", "fields": {}}]},
            dr_rest,
        )
        self.assertTrue(any("handle_owner_conflict" in e for e in rec_conf), rec_conf)

    def _assert_patch_cover_ownership_preflight(self) -> None:
        e_inv1 = self._sample_inv_entry("INV-111111")
        dr_own = HandoffDraft(
            entries=[
                {
                    "id": "new-author",
                    "title": "Unrelated proposal",
                    "statement": "Unrelated statement.",
                    "target": e_inv1["target"],
                },
                {
                    "id": "stat-only",
                    "invariant_id": "INV-111111",
                    "statement": "Statement only without sidecar target.",
                },
                e_inv1,
            ],
            history=[
                {
                    "subject": "INV-111111",
                    "disposition": "no_impact",
                    "covers": [{"id": "RLZ-111111"}],
                }
            ],
        )
        for cov, disp, token in (
            ([{"id": "RLZ-222222"}], "no_impact", "foreign_cover_id"),
            ([{"handoff": "new-author"}], "extended", "unknown_handoff_cover"),
            ([{"handoff": "stat-only"}], "extended", "unknown_handoff_cover"),
        ):
            errs = stage3_mqc._validate_patch_pre(
                {
                    "upsert_history": [
                        {
                            "subject": "INV-111111",
                            "disposition": disp,
                            "covers": cov,
                            "reason": "check cover",
                        }
                    ]
                },
                dr_own,
            )
            self.assertTrue(any(token in e for e in errs), errs)
        ok_owned_ho = stage3_mqc._validate_patch_pre(
            {
                "upsert_history": [
                    {
                        "subject": "INV-111111",
                        "disposition": "extended",
                        "covers": [{"handoff": "e1"}],
                        "reason": "owned handoff entry with target",
                    }
                ]
            },
            dr_own,
        )
        self.assertEqual(ok_owned_ho, [])

    def _assert_exact_offending_and_one_based_history(self) -> None:
        dr_rz = HandoffDraft(
            history=[{"subject": "first"}, {"subject": "second", "disposition": "raise"}]
        )
        ref_rz = ar_bridge._refused_write(
            "history[2]",
            "second row invalid",
            vp=ValidationProblem(
                code="write_refused",
                where_section="history",
                where_index=2,
                where_field="disposition",
                target_id="second",
                message="second row invalid",
            ),
        )
        sel_rz = stage3_mqc._select_affected(dr_rz, stage3_rejudge._extract_reply_problems(ref_rz))
        self.assertEqual([h["subject"] for h in sel_rz["history"]], ["second"])
        cands = [
            {"sourceFile": "a.py", "onboardingFile": "a.py.md", "classification": "c"},
            {"sourceFile": "src/a.py", "onboardingFile": "src/a.py.md", "classification": "c"},
        ]
        self.assertEqual(
            [
                c["sourceFile"]
                for c in stage3_coherence._offending_candidates(cands, [{"target_id": "src/a.py"}])
            ],
            ["src/a.py"],
        )
        self.assertEqual(
            [
                c["sourceFile"]
                for c in stage3_coherence._offending_candidates(
                    cands, [{"where": "judgments[1].evidenceRef"}]
                )
            ],
            ["a.py"],
        )
        self.assertEqual(
            [
                c["sourceFile"]
                for c in stage3_coherence._offending_candidates(
                    cands, [{"where": "judgments[2].evidenceRef"}]
                )
            ],
            ["src/a.py"],
        )

    def _assert_coherence_evidence_ref_validation(self, tmp_path: Path) -> None:
        cfg = _make_cfg(tmp_path)
        ob_file = cfg.memory_root / "onboarding" / "dashboard" / "scripts" / "overview.md"
        ob_file.parent.mkdir(parents=True, exist_ok=True)
        ob_file.write_text("# Scripts overview\n", encoding="utf-8")
        contract = SimpleNamespace(
            code_worktree=cfg.code_root,
            memory_worktree=cfg.memory_root,
            task_root=tmp_path / "task",
        )
        err_hint = stage3_coherence._validate_coherence_evidence_ref(
            contract, "memory:dashboard/scripts/overview.md"
        )
        assert err_hint is not None
        self.assertIn("existing scoped file", err_hint)
        self.assertIn("did you mean memory:onboarding/dashboard/scripts/overview.md?", err_hint)
        self.assertIsNone(
            stage3_coherence._validate_coherence_evidence_ref(
                contract, "memory:onboarding/dashboard/scripts/overview.md"
            )
        )
        err_no_hint = stage3_coherence._validate_coherence_evidence_ref(
            contract, "memory:does/not/exist.md"
        )
        assert err_no_hint is not None
        self.assertNotIn("did you mean", err_no_hint)
        (cfg.code_root / "dashboard" / "scripts").mkdir(parents=True, exist_ok=True)
        dir_truth = stage3_ct.CoherenceCandidateTruth(
            source_file="dashboard/scripts",
            onboarding_file="dashboard/scripts/overview.md",
            card_rel="onboarding/dashboard/scripts/overview.md",
            sidecar_rel="onboarding/dashboard/scripts/overview.json",
            source_exists=True,
            source_status="modified",
            card_md_exists=True,
            card_md_changed=False,
            sidecar_exists=True,
            sidecar_changed=False,
            prose_changed=False,
            card_deleted=False,
        )
        err_dir = stage3_coherence._validate_coherence_evidence_ref(
            contract, "code:dashboard/scripts", truth=dir_truth
        )
        assert err_dir is not None
        self.assertIn("memory:onboarding/dashboard/scripts/overview.md", err_dir)
        exp_key = ("dashboard/scripts", "dashboard/scripts/overview.md", "route-overview")
        absorb_errs = stage3_coherence._absorb_judgments(
            {
                "judgments": [
                    {
                        "sourceFile": "dashboard/scripts",
                        "onboardingFile": "onboarding/dashboard/scripts/overview.md",
                        "classification": "route-overview",
                        "disposition": "reconciled",
                        "rationale": "Prefixed onboardingFile.",
                        "evidenceRef": "memory:onboarding/dashboard/scripts/overview.md",
                    },
                    {
                        "sourceFile": "dashboard/scripts",
                        "onboardingFile": "dashboard/scripts/overview.md",
                        "classification": "route-overview",
                        "disposition": "bogus",
                        "rationale": "Invalid disposition.",
                        "evidenceRef": "memory:onboarding/dashboard/scripts/overview.md",
                    },
                ]
            },
            {exp_key},
            {},
            stage3_coherence._CoherenceEnv(changed_mem=[], summaries={}),
            contract=contract,
        )
        self.assertEqual(len(absorb_errs), 2)
        self.assertIn("verbatim", absorb_errs[0]["error"])
        self.assertIn("invalid disposition", absorb_errs[1]["error"])
        self._assert_coherence_evidence_ref_reask(cfg, contract)

    def _assert_coherence_evidence_ref_reask(self, cfg: PipelineConfig, contract: Any) -> None:
        cand = {
            "sourceFile": "dashboard/scripts/build.ts",
            "onboardingFile": "dashboard/scripts/overview.md",
            "classification": "source_changed",
        }
        replies: list[LLMCallResult | dict[str, Any]] = [
            {
                "judgments": [
                    {
                        **cand,
                        "disposition": "reconciled",
                        "rationale": "Overview stays current.",
                        "evidenceRef": ref,
                    }
                ]
            }
            for ref in (
                "memory:dashboard/scripts/overview.md",
                "memory:onboarding/dashboard/scripts/overview.md",
            )
        ]
        backend = _ScriptedBackend(replies=replies)
        coh_client = BatchModelClient(backend=backend, system_prompt="sys")
        ctx = stage3_publish.Stage3Inputs(
            cfg=cfg,
            stage0=_make_stage0(),
            stage1=Stage1Result(),
            stage2=Stage2Result(),
            bridge=cast(Any, SimpleNamespace(contract=contract)),
            client=coh_client,
            draft=HandoffDraft(),
            provenance=ProvenanceLedger(),
            result=stage3_publish.Stage3Result(),
        )
        valid: dict[tuple[str, str, str], dict[str, Any]] = {}
        stage3_coherence._judge_one_coherence_batch(
            ctx,
            stage3_coherence._CoherenceEnv(changed_mem=[], summaries={}),
            "batch1_of_1",
            [cand],
            valid,
        )
        self.assertEqual(len(coh_client.calls), 2)
        self.assertEqual(coh_client.calls[1].phase, "stage3_coherence_repair")
        reask_prompt = backend.requests[1].user_prompt
        self.assertIn("memory:onboarding/dashboard/scripts/overview.md", reask_prompt)
        self.assertIn("did you mean memory:onboarding/dashboard/scripts/overview.md?", reask_prompt)
        self.assertEqual(
            valid[stage3_coherence._tuple_key(cand)]["evidenceRef"],
            "memory:onboarding/dashboard/scripts/overview.md",
        )
        self.assertFalse(ctx.provenance.deterministic_alignments)
        prompt_text = build_stage3_coherence_prompt([cand], changed_memory_files=[], summaries={})
        self.assertIn("memory:onboarding/", prompt_text)

    def _setup_coherence_entity_fixture(
        self, tmp_path: Path
    ) -> tuple[Path, Path, str, str, dict[str, str]]:
        code, mem = tmp_path / "code", tmp_path / "mem"
        for sub in (
            code / "src",
            code / "models",
            mem / "onboarding" / "models",
            mem / "onboarding" / "src",
        ):
            sub.mkdir(parents=True)
        for p, txt in (
            (code / "src" / "live_a.py", "A = 1\n"),
            (code / "src" / "live_b.py", "B = 1\n"),
            (code / "src" / "retired.py", "R = 1\n"),
            (code / "src" / "batching.py", "count = 0\n"),
            (code / "models" / "benchmarks.py", "BENCH = 1\n"),
            (mem / "onboarding" / "models" / "overview.md", "# Models Overview\n"),
            (mem / "onboarding" / "models" / "benchmarks.py.md", "# benchmarks.py\n\nPolicy.\n"),
            (mem / "onboarding" / "src" / "batching.py.md", "# batching.py\n\nBatcher.\n"),
        ):
            p.write_text(txt, encoding="utf-8")
        base_entities = (
            "# Entities\n\n## Entity Fingerprints\n\n"
            "| Entity | Algorithm | Fingerprint | Evidence Paths |\n"
            "| --- | --- | --- | --- |\n"
            "| Live Entity | `git-blob-set-v1` | `sha256:1` | `src/live_a.py`; `src/live_b.py` |\n"
            "| Unchanged Entity | `git-blob-set-v1` | `sha256:2` | `src/live_a.py` |\n"
            "| Retired Entity | `git-blob-set-v1` | `sha256:3` | `src/retired.py` |\n\n"
            "## Entity Inventory\n\n"
            "### Live Entity\n\nLive.\n\n### Unchanged Entity\n\nStatic.\n\n### Retired Entity\n\nOld.\n"
        )
        (mem / "onboarding" / "entities.md").write_text(base_entities, encoding="utf-8")
        for repo in (code, mem):
            _git_fixture(repo, "init", "-q")
            _git_fixture(repo, "config", "user.email", "t@e.com")
            _git_fixture(repo, "config", "user.name", "T")
            _git_fixture(repo, "add", "-A")
            _git_fixture(repo, "commit", "-q", "-m", "base")
        cbase, mbase = (
            _git_fixture(code, "rev-parse", "HEAD"),
            _git_fixture(mem, "rev-parse", "HEAD"),
        )
        (code / "src" / "live_b.py").write_text("B = 2\n", encoding="utf-8")
        (code / "src" / "batching.py").write_text("count = 1  # telemetry\n", encoding="utf-8")
        (code / "src" / "retired.py").unlink()
        (code / "models" / "benchmarks.py").unlink()
        (mem / "onboarding" / "models" / "benchmarks.py.md").unlink()
        updated_entities = (
            "# Entities\n\n## Entity Fingerprints\n\n"
            "| Entity | Algorithm | Fingerprint | Evidence Paths |\n"
            "| --- | --- | --- | --- |\n"
            "| Live Entity | `git-blob-set-v1` | `sha256:1b` | `src/live_a.py`; `src/live_b.py` |\n"
            "| Unchanged Entity | `git-blob-set-v1` | `sha256:2` | `src/live_a.py` |\n\n"
            "## Entity Inventory\n\n### Live Entity\n\nLive.\n\n### Unchanged Entity\n\nStatic.\n"
        )
        (mem / "onboarding" / "entities.md").write_text(updated_entities, encoding="utf-8")
        diffs = {
            "src/live_b.py": (
                "diff --git a/src/live_b.py b/src/live_b.py\nindex 1111111..2222222 100644\n"
                "--- a/src/live_b.py\n+++ b/src/live_b.py\n@@ -1 +1 @@\n-B = 1\n+B = 2\n"
            ),
            "src/batching.py": (
                "diff --git a/src/batching.py b/src/batching.py\nindex 1111111..3333333 100644\n"
                "--- a/src/batching.py\n+++ b/src/batching.py\n"
                "@@ -1 +1 @@\n-count = 0\n+count = 1  # telemetry\n" + ("+pad\n" * 400)
            ),
        }
        return code, mem, cbase, mbase, diffs

    def _assert_coherence_entity_deletion_and_diff_grounding(self, tmp_path: Path) -> None:
        code, mem, cbase, mbase, diffs = self._setup_coherence_entity_fixture(tmp_path)
        cands = [
            {
                "sourceFile": "entity:Live Entity",
                "onboardingFile": "entities.md",
                "classification": "entity-row",
            },
            {
                "sourceFile": "entity:Unchanged Entity",
                "onboardingFile": "entities.md",
                "classification": "entity-row",
            },
            {
                "sourceFile": "entity:Retired Entity",
                "onboardingFile": "entities.md",
                "classification": "entity-row",
            },
            {
                "sourceFile": "models/benchmarks.py",
                "onboardingFile": "models/benchmarks.py.md",
                "classification": "file-sidecar",
            },
            {
                "sourceFile": "src/batching.py",
                "onboardingFile": "src/batching.py.md",
                "classification": "file-sidecar",
            },
        ]
        tctx = stage3_ct.CoherenceTruthContext(code_base=cbase, memory_base=mbase, file_diffs=diffs)
        truth = stage3_ct.collect_coherence_truth(code, mem, cands, tctx)
        self._assert_entity_rows_truth(truth)
        self._assert_deleted_card_and_prompt_grounding((code, mem), cands, tctx, truth)
        self._assert_coherence_diff_excerpt_and_route_sources(code, mem, mbase)

    def _assert_entity_rows_truth(
        self, truth: dict[tuple[str, str], stage3_ct.CoherenceCandidateTruth]
    ) -> None:
        t_live = truth[("entity:Live Entity", "entities.md")]
        self.assertTrue(t_live.source_exists and t_live.entity_row_present)
        self.assertEqual(t_live.source_status, "modified")
        self.assertEqual(t_live.existing_backing_sources, ("src/live_a.py", "src/live_b.py"))
        self.assertEqual(t_live.missing_backing_sources, ())
        self.assertEqual(t_live.changed_backing_sources, {"src/live_b.py": "modified"})
        f_live = t_live.to_prompt_facts()
        self.assertEqual(f_live["classification"], "entity-row")
        self.assertEqual(f_live["existing_backing_sources"], ["src/live_a.py", "src/live_b.py"])
        self.assertEqual(f_live["changed_backing_sources"], {"src/live_b.py": "modified"})
        self.assertIn("+B = 2", f_live["source_diff_excerpt"])
        self.assertNotIn("diff --git", f_live["source_diff_excerpt"])
        t_unch = truth[("entity:Unchanged Entity", "entities.md")]
        self.assertTrue(t_unch.source_exists and t_unch.source_status == "unchanged")
        self.assertEqual(t_unch.changed_backing_sources, {})
        t_ret = truth[("entity:Retired Entity", "entities.md")]
        self.assertFalse(t_ret.entity_row_present or t_ret.source_exists)
        self.assertEqual(t_ret.source_status, "deleted")
        self.assertEqual(t_ret.missing_backing_sources, ("src/retired.py",))
        self.assertEqual(t_ret.changed_backing_sources, {"src/retired.py": "deleted"})

    def _assert_deleted_card_and_prompt_grounding(
        self,
        roots: tuple[Path, Path],
        cands: list[dict[str, Any]],
        tctx: stage3_ct.CoherenceTruthContext,
        truth: dict[tuple[str, str], stage3_ct.CoherenceCandidateTruth],
    ) -> None:
        code, mem = roots
        t_del = truth[("models/benchmarks.py", "models/benchmarks.py.md")]
        self.assertTrue(t_del.card_deleted and not t_del.source_exists and not t_del.prose_changed)
        self.assertEqual(t_del.card_action, "deleted")
        self.assertEqual(t_del.fallback_evidence_ref, "memory:onboarding/models/overview.md")
        self.assertFalse(t_del.fallback_evidence_changed)
        f_del = t_del.to_prompt_facts()
        self.assertEqual(
            (f_del["card_action"], f_del["fallback_evidence_changed"], f_del["prose_changed"]),
            ("deleted", False, False),
        )
        (mem / "onboarding" / "models" / "overview.md").write_text(
            "# Models Overview\n\nUpdated.\n", encoding="utf-8"
        )
        truth2 = stage3_ct.collect_coherence_truth(code, mem, [cands[3]], tctx)
        self.assertTrue(
            truth2[("models/benchmarks.py", "models/benchmarks.py.md")].fallback_evidence_changed
        )
        f_batch = truth[("src/batching.py", "src/batching.py.md")].to_prompt_facts()
        self.assertIn("+count = 1  # telemetry", f_batch["source_diff_excerpt"])
        self.assertLessEqual(len(f_batch["source_diff_excerpt"]), 1600)
        self.assertIn("more changed line(s) omitted", f_batch["source_diff_excerpt"])
        self.assertNotIn("diff --git", f_batch["source_diff_excerpt"])
        prompt = build_stage3_coherence_prompt(
            stage3_coherence._enrich(cands, truth), changed_memory_files=[], summaries={}
        )
        self.assertIn("source_diff_excerpt", prompt)
        self.assertIn("changed_route_sources", prompt)
        self.assertIn("fallback_evidence_changed=false", prompt)
        self.assertIn("NEVER claim the deleted card's content was absorbed", prompt)
        self.assertIn(
            "NEVER describe a live entity with `existing_backing_sources` as deleted", prompt
        )

    def _assert_coherence_diff_excerpt_and_route_sources(
        self, code: Path, mem: Path, mbase: str
    ) -> None:
        batch_diff = (
            "diff --git a/src/batching.py b/src/batching.py\n"
            "--- a/src/batching.py\n+++ b/src/batching.py\n"
            "@@ -340,6 +340,7 @@ class BatchModelClient:\n"
            "     #: Per-item output-token estimates unchanged comment\n"
            "+    def max_prompt_chars(self) -> int:\n"
            "+        return self.profile.context_window_chars\n"
        )
        ex_batch = stage3_ct._bound_diff_excerpt(
            {"src/batching.py": batch_diff}, ["src/batching.py"]
        )
        self.assertIn("@@ -340,6 +340,7 @@", ex_batch)
        self.assertIn("+    def max_prompt_chars(self) -> int:", ex_batch)
        self.assertNotIn("BatchModelClient", ex_batch)
        self.assertNotIn("Per-item output-token estimates", ex_batch)
        host_diff = (
            "diff --git a/docs/host.md b/docs/host.md\n"
            "--- a/docs/host.md\n+++ b/docs/host.md\n"
            "@@ -1,6 +1,14 @@\n"
            " existing intro\n"
            "+Observer attachment requires a reachable host daemon.\n"
            "+Do not confuse host reachability with subscription state.\n"
        )
        ex_host = stage3_ct._bound_diff_excerpt({"docs/host.md": host_diff}, ["docs/host.md"])
        self.assertIn("+Observer attachment requires a reachable host daemon.", ex_host)
        self.assertNotIn("existing intro", ex_host)
        (code / "application").mkdir(exist_ok=True)
        (code / "application" / "landing_answer_shapes.py").write_text("X = 1\n", encoding="utf-8")
        (code / "models" / "worktree.py").write_text("W = 1\n", encoding="utf-8")
        _git_fixture(code, "add", "application/landing_answer_shapes.py", "models/worktree.py")
        _git_fixture(code, "commit", "-q", "-m", "route baseline")
        cbase_rt = _git_fixture(code, "rev-parse", "HEAD")
        (code / "application" / "landing_answer_shapes.py").write_text("X = 2\n", encoding="utf-8")
        (code / "application" / "answer.py").write_text("Y = 1\n", encoding="utf-8")
        rt_cand = {
            "sourceFile": "application",
            "onboardingFile": "application/overview.md",
            "classification": "route-overview",
        }
        rt_truth = stage3_ct.collect_coherence_truth(
            code,
            mem,
            [rt_cand],
            stage3_ct.CoherenceTruthContext(code_base=cbase_rt, memory_base=mbase),
        )[("application", "application/overview.md")]
        expected = {
            "application/answer.py": "added",
            "application/landing_answer_shapes.py": "modified",
        }
        self.assertEqual(dict(rt_truth.changed_route_sources), expected)
        self.assertNotIn("models/worktree.py", rt_truth.changed_route_sources)
        self.assertEqual(rt_truth.to_prompt_facts()["changed_route_sources"], expected)
