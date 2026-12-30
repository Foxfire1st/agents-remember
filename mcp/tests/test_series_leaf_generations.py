"""End-to-end real-Git and real-archive tests for multi-generation leaf chain proof."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import cast

from agents_remember.application.knowledge_gate import KnowledgeGate
from agents_remember.memory.conversion.base import GitBaseConverter
from agents_remember.memory_quality.knowledge_validator.commit_route import (
    GitKnowledgeValidation,
)
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_location import (
    reserve_new_lifecycle_operation_location,
)
from agents_remember.worktrees.publication_admission import (
    CorruptArchiveAuthorityError,
    publication_ranges,
)
from agents_remember.worktrees.queue.closeout_queue import CloseoutQueueError
from agents_remember.worktrees.series_chain import (
    ExpansionTips,
    GenerationKey,
    LandedLeafGeneration,
    expand_landed_leaf_generations,
)
from agents_remember.worktrees.series_closeout import (
    _exact_atomic_landing_chain,
    empty_landing_leaf_ids,
    landed_chain_refusal,
)
from agents_remember.worktrees.series_leaf_contracts import exact_atomic_leaf_contracts
from agents_remember.worktrees.services import (
    WorktreeServices,
    bind_worktree_services,
    reset_worktree_services,
)
from agents_remember.worktrees.worktree_contract import (
    contract_publication_text,
    load_contract,
    write_contract,
)
from series_leaf_generations_test_support import (
    GenerationSpec,
    ReopenSeriesWorld,
    build_integrate_record,
    commit_files,
    run_git,
)


def _bind_ports() -> None:
    bind_worktree_services(
        WorktreeServices(
            memory_quality=cast(object, None),  # type: ignore[arg-type]
            citation_guard=cast(object, None),  # type: ignore[arg-type]
            knowledge_validation=GitKnowledgeValidation(base_converter=GitBaseConverter()),
            knowledge_gate=KnowledgeGate(),
        )
    )


class MultiGenerationLeafChainTests(unittest.TestCase):
    """Real Git + real terminal-archive verification of multi-generation reopen shapes."""

    def setUp(self) -> None:
        _bind_ports()
        self.addCleanup(reset_worktree_services)

    def _new_world(
        self,
        tmp: str,
        *,
        workflow: str = "local",
        with_origin: bool = False,
    ) -> ReopenSeriesWorld:
        world = ReopenSeriesWorld(
            Path(tmp),
            workflow=workflow,  # type: ignore[arg-type]
            with_origin=with_origin,
        )
        self.addCleanup(world.cleanup)
        return world

    def test_two_leaf_reopen_checkpoint_false_and_foreign_negative_control(self) -> None:
        """261130-FEA-L7 shape: L6 -> L7#1 -> L7#2 passes, while a foreign commit refuses."""

        with tempfile.TemporaryDirectory() as tmp:
            w = self._new_world(tmp)
            w.register_leaf("L6")
            w.register_leaf("L7")

            b0_c, b0_m = w.tips()
            l6_c, l6_m = w.commit_on_master({"l6.txt": "l6\n"}, {"l6.md": "# l6\n"}, "L6")
            c_l6 = w.publish_live_generation("L6", GenerationSpec(b0_c, l6_c, b0_m, l6_m))
            w.archive_generation(c_l6)

            l7_g1_c, l7_g1_m = w.commit_on_master(
                {"l7a.txt": "g1\n"}, {"l7a.md": "# g1\n"}, "L7 gen 1"
            )
            c_l7_g1 = w.publish_live_generation("L7", GenerationSpec(l6_c, l7_g1_c, l6_m, l7_g1_m))
            reopened, _ = w.archive_generation(c_l7_g1, reopen_after=True)

            l7_g2_c, l7_g2_m = w.commit_on_master(
                {"l7b.txt": "g2\n"}, {"l7b.md": "# g2\n"}, "L7 gen 2"
            )
            c_l7_g2 = w.publish_live_generation(
                "L7",
                GenerationSpec(l7_g1_c, l7_g2_c, l7_g1_m, l7_g2_m),
                successor_from=reopened,
            )
            w.archive_generation(c_l7_g2)

            code_tip, mem_tip = w.tips()
            self.assertIsNone(
                landed_chain_refusal(
                    w.series,
                    code_tip=code_tip,
                    memory_tip=mem_tip,
                    require_all=True,
                    checkpoint=False,
                )
            )
            ordered = _exact_atomic_landing_chain(w.series)
            self.assertEqual([c.leaf_id for c in ordered], ["L6", "L7", "L7"])

            # Negative control: genuine foreign commit must still refuse naming that commit.
            foreign_c, _ = w.commit_on_master({"foreign.txt": "bad\n"}, None, "foreign")
            refusal = landed_chain_refusal(
                w.series,
                code_tip=foreign_c,
                memory_tip=mem_tip,
                require_all=True,
                checkpoint=False,
            )
            self.assertIsNotNone(refusal)
            assert refusal is not None
            self.assertIn(foreign_c, refusal)

    def test_single_leaf_reopen_checkpoint_true_and_straddling_memory_cutoff(self) -> None:
        """261112-BUG-L114 shape (checkpoint=True Step 0) plus straddling memory cutoff."""

        with tempfile.TemporaryDirectory() as tmp:
            w = self._new_world(tmp, with_origin=True)
            w.register_leaf("L1")
            b0_c, b0_m = w.tips()
            # Cutoff B sits at L1#1 on memory while code advances before B (straddling B).
            g1_c, g1_m = w.commit_on_master({"a.txt": "1\n"}, {"a.md": "1\n"}, "L1 gen 1")
            c1 = w.publish_live_generation("L1", GenerationSpec(b0_c, g1_c, b0_m, g1_m))
            reopened, _ = w.archive_generation(c1, reopen_after=True)

            # Advance main + origin/main to cutoff B = (b0_c, g1_m) — Gen 1 <= B on memory,
            # Gen 1 > B on code (so Gen 1 is pending in Step 0 from B, then Gen 2 follows).
            run_git(w.memory, "checkout", "-q", "main")
            run_git(w.memory, "merge", "-q", "--ff-only", g1_m)
            w.push_origin_main()
            w.update_series(code_base_commit=b0_c, memory_base_commit=g1_m)

            g2_c, g2_m = w.commit_on_master({"b.txt": "2\n"}, {"b.md": "2\n"}, "L1 gen 2")
            c2 = w.publish_live_generation(
                "L1",
                GenerationSpec(g1_c, g2_c, g1_m, g2_m),
                successor_from=reopened,
            )
            w.archive_generation(c2)

            code_tip, mem_tip = w.tips()
            self.assertIsNone(
                landed_chain_refusal(
                    w.series,
                    code_tip=code_tip,
                    memory_tip=mem_tip,
                    require_all=False,
                    checkpoint=True,
                )
            )
            # Now advance BOTH main + origin/main to (g1_c, g1_m) so Gen 1 <= B and Gen 2 > B.
            run_git(w.code, "checkout", "-q", "main")
            run_git(w.code, "merge", "-q", "--ff-only", g1_c)
            w.push_origin_main()
            w.update_series(code_base_commit=g1_c, memory_base_commit=g1_m)
            self.assertIsNone(
                landed_chain_refusal(
                    w.series,
                    code_tip=code_tip,
                    memory_tip=mem_tip,
                    require_all=False,
                    checkpoint=True,
                )
            )

    def test_three_generation_reopen_with_per_generation_sync_log(self) -> None:
        """261112-BUG-L69 shape: 3 landed generations each contributing its own sync_log."""

        with tempfile.TemporaryDirectory() as tmp:
            w = self._new_world(tmp)
            w.register_leaf("L69")
            b0_c, b0_m = w.tips()

            # Upstream sync 1 before Gen 1 lands
            run_git(w.code, "checkout", "-q", "main")
            s1_c = commit_files(w.code, {"up1.txt": "u1\n"}, "upstream 1")
            run_git(w.code, "checkout", "-q", "ar/master")
            run_git(w.code, "merge", "-q", "--no-ff", s1_c, "-m", "sync 1")
            m1_c = run_git(w.code, "rev-parse", "ar/master")
            g1_c, g1_m = w.commit_on_master({"g1.txt": "1\n"}, {"g1.md": "1\n"}, "gen 1")
            sync1 = (
                {
                    "codeBaseFrom": b0_c,
                    "codeBaseTo": m1_c,
                    "codeHeadTo": m1_c,
                    "codeSourceTo": s1_c,
                    "memoryBaseFrom": b0_m,
                    "memoryBaseTo": b0_m,
                    "memoryHeadTo": b0_m,
                    "memorySourceTo": b0_m,
                },
            )
            c1 = w.publish_live_generation("L69", GenerationSpec(b0_c, g1_c, b0_m, g1_m, sync1))
            r1, _ = w.archive_generation(c1, reopen_after=True)

            # Upstream sync 2 during Gen 2
            run_git(w.code, "checkout", "-q", "main")
            s2_c = commit_files(w.code, {"up2.txt": "u2\n"}, "upstream 2")
            run_git(w.code, "checkout", "-q", "ar/master")
            run_git(w.code, "merge", "-q", "--no-ff", s2_c, "-m", "sync 2")
            m2_c = run_git(w.code, "rev-parse", "ar/master")
            g2_c, g2_m = w.commit_on_master({"g2.txt": "2\n"}, {"g2.md": "2\n"}, "gen 2")
            sync2 = (
                {
                    "codeBaseFrom": g1_c,
                    "codeBaseTo": m2_c,
                    "codeHeadTo": m2_c,
                    "codeSourceTo": s2_c,
                    "memoryBaseFrom": g1_m,
                    "memoryBaseTo": g1_m,
                    "memoryHeadTo": g1_m,
                    "memorySourceTo": g1_m,
                },
            )
            c2 = w.publish_live_generation(
                "L69", GenerationSpec(g1_c, g2_c, g1_m, g2_m, sync2), successor_from=r1
            )
            r2, _ = w.archive_generation(c2, reopen_after=True)

            g3_c, g3_m = w.commit_on_master({"g3.txt": "3\n"}, {"g3.md": "3\n"}, "gen 3")
            w.publish_live_generation(
                "L69", GenerationSpec(g2_c, g3_c, g2_m, g3_m), successor_from=r2
            )

            code_tip, mem_tip = w.tips()
            self.assertIsNone(
                landed_chain_refusal(
                    w.series,
                    code_tip=code_tip,
                    memory_tip=mem_tip,
                    require_all=True,
                    checkpoint=False,
                )
            )

    def test_interleaved_same_code_memory_only_paired_empties_and_over_64_hops(self) -> None:
        """Interleaved L1#1->L2->L1#2, memory-only L79, paired empties, and 66 predecessor hops."""

        with tempfile.TemporaryDirectory() as tmp:
            w = self._new_world(tmp)
            w.register_leaf("L1")
            w.register_leaf("L2")
            w.register_leaf("L79")
            w.register_leaf("LDEEP")
            b0_c, b0_m = w.tips()

            # Interleaved: L1#1 -> L2 -> L1#2 (paired empty landing on L1#2!)
            c_1a, m_1a = w.commit_on_master({"l1a.txt": "1\n"}, {"l1a.md": "1\n"}, "L1#1")
            l1_g1 = w.publish_live_generation("L1", GenerationSpec(b0_c, c_1a, b0_m, m_1a))
            l1_r1, _ = w.archive_generation(l1_g1, reopen_after=True)

            c_2, m_2 = w.commit_on_master({"l2.txt": "2\n"}, {"l2.md": "2\n"}, "L2")
            l2_g1 = w.publish_live_generation("L2", GenerationSpec(c_1a, c_2, m_1a, m_2))
            w.archive_generation(l2_g1)

            # L1#2 is a paired empty landing standing on L2's landing pair
            w.publish_live_generation(
                "L1", GenerationSpec(c_2, c_2, m_2, m_2), successor_from=l1_r1
            )
            self.assertEqual(empty_landing_leaf_ids(w.series), ["L1"])

            # L79: Gen 1 moves code+mem; Gen 2 is same-code memory-only
            c_79a, m_79a = w.commit_on_master({"l79.txt": "1\n"}, {"l79a.md": "1\n"}, "L79#1")
            l79_g1 = w.publish_live_generation("L79", GenerationSpec(c_2, c_79a, m_2, m_79a))
            l79_r1, _ = w.archive_generation(l79_g1, reopen_after=True)
            c_79b, m_79b = w.commit_on_master(None, {"l79b.md": "2\n"}, "L79#2 mem only")
            self.assertEqual(c_79b, c_79a)
            l79_g2 = w.publish_live_generation(
                "L79", GenerationSpec(c_79a, c_79b, m_79a, m_79b), successor_from=l79_r1
            )
            w.archive_generation(l79_g2)

            # LDEEP: 66 archived predecessor hops (mix of 1 landed + 65 empty/abandoned hops)
            # proving zero artificial hop cap (INV-M3N2Y5 "without limit").
            prev_reopened = None
            cur_c, cur_m = c_79b, m_79b
            for hop in range(66):
                if hop == 0:
                    nxt_c, nxt_m = w.commit_on_master(
                        {"deep0.txt": "0\n"}, {"deep0.md": "0\n"}, "deep hop 0"
                    )
                    gen = w.publish_live_generation(
                        "LDEEP", GenerationSpec(cur_c, nxt_c, cur_m, nxt_m)
                    )
                    prev_reopened, _ = w.archive_generation(gen, reopen_after=True)
                    cur_c, cur_m = nxt_c, nxt_m
                else:
                    gen = w.publish_live_generation(
                        "LDEEP",
                        GenerationSpec(cur_c, cur_c, cur_m, cur_m, landed=False),
                        successor_from=prev_reopened,
                    )
                    prev_reopened, _ = w.archive_generation(gen, operation="worktree_abandon")
            final_c, final_m = w.commit_on_master(
                {"deep_live.txt": "live\n"}, {"deep_live.md": "live\n"}, "deep live"
            )
            w.publish_live_generation(
                "LDEEP",
                GenerationSpec(cur_c, final_c, cur_m, final_m),
                successor_from=prev_reopened,
            )

            code_tip, mem_tip = w.tips()
            contracts = exact_atomic_leaf_contracts(w.series, require_all=True)
            gens = expand_landed_leaf_generations(
                w.series,
                contracts,
                tips=ExpansionTips(code_tip=code_tip, memory_tip=mem_tip),
                require_all=True,
            )
            deep_gens = [k for k in gens if k.leaf_id == "LDEEP"]
            self.assertEqual(len(deep_gens), 2)
            self.assertIsNone(
                landed_chain_refusal(
                    w.series,
                    code_tip=code_tip,
                    memory_tip=mem_tip,
                    require_all=True,
                    checkpoint=False,
                )
            )

    def test_landed_abandoned_landed_traversal_and_non_widening_vs_abandoned_row(self) -> None:
        """Abandoned intermediate hop is skipped cleanly with zero authority widening."""

        with tempfile.TemporaryDirectory() as tmp:
            w = self._new_world(tmp)
            w.register_leaf("L1")
            w.register_leaf("LAB", status="abandoned")
            b0_c, b0_m = w.tips()

            g1_c, g1_m = w.commit_on_master({"g1.txt": "1\n"}, {"g1.md": "1\n"}, "L1#1")
            c1 = w.publish_live_generation("L1", GenerationSpec(b0_c, g1_c, b0_m, g1_m))
            r1, _ = w.archive_generation(c1, reopen_after=True)

            # Create a foreign side commit and attach it to Gen 2's sync_log before abandoning Gen 2.
            run_git(w.code, "checkout", "-q", "-b", "smuggled", g1_c)
            smuggled = commit_files(w.code, {"smuggled.txt": "no\n"}, "smuggled side")
            run_git(w.code, "checkout", "-q", "ar/master")
            bogus_sync = (
                {
                    "codeBaseFrom": g1_c,
                    "codeBaseTo": smuggled,
                    "codeHeadTo": smuggled,
                    "codeSourceTo": smuggled,
                },
            )
            c2 = w.publish_live_generation(
                "L1",
                GenerationSpec(g1_c, g1_c, g1_m, g1_m, sync_log=bogus_sync, landed=False),
                successor_from=r1,
            )
            abandoned, _ = w.archive_generation(c2, operation="worktree_abandon")

            g3_c, g3_m = w.commit_on_master({"g3.txt": "3\n"}, {"g3.md": "3\n"}, "L1#3")
            w.publish_live_generation(
                "L1", GenerationSpec(g1_c, g3_c, g1_m, g3_m), successor_from=abandoned
            )

            code_tip, mem_tip = w.tips()
            self.assertIsNone(
                landed_chain_refusal(
                    w.series,
                    code_tip=code_tip,
                    memory_tip=mem_tip,
                    require_all=True,
                    checkpoint=False,
                )
            )
            # Authority Non-Widening: merging smuggled commit must NOT be admitted by abandoned Gen 2.
            run_git(w.code, "merge", "-q", "--no-ff", smuggled, "-m", "smuggle merge")
            bad_tip = run_git(w.code, "rev-parse", "ar/master")
            refusal = landed_chain_refusal(
                w.series,
                code_tip=bad_tip,
                memory_tip=mem_tip,
                require_all=True,
                checkpoint=False,
            )
            self.assertIsNotNone(refusal)
            assert refusal is not None
            self.assertIn(smuggled, refusal)

    def test_locator_states_a_b_c_missing_require_all_and_non_leaf_boundary(self) -> None:
        """State A, State B (reserved/addressable), State C, missing on reopen, live gate."""

        with tempfile.TemporaryDirectory() as tmp:
            w = self._new_world(tmp)
            w.register_leaf("L1")
            b0_c, b0_m = w.tips()
            g1_c, g1_m = w.commit_on_master({"g1.txt": "1\n"}, {"g1.md": "1\n"}, "L1#1")
            c1 = w.publish_live_generation("L1", GenerationSpec(b0_c, g1_c, b0_m, g1_m))
            reopened, _ = w.archive_generation(c1, reopen_after=True)
            code_tip, mem_tip = w.tips()

            # State A: require_all=True MUST refuse (live not landed); require_all=False ADMITS Gen 1!
            refusal_all = landed_chain_refusal(
                w.series,
                code_tip=code_tip,
                memory_tip=mem_tip,
                require_all=True,
                checkpoint=False,
            )
            self.assertIsNotNone(refusal_all)
            self.assertIsNone(
                landed_chain_refusal(
                    w.series,
                    code_tip=code_tip,
                    memory_tip=mem_tip,
                    require_all=False,
                    checkpoint=False,
                )
            )

            # Non-leaf boundary (reopen_series): passing series contract as leaf refuses.
            with self.assertRaises(CloseoutQueueError) as non_leaf:
                expand_landed_leaf_generations(
                    w.series,
                    {"SERIES": w.series},
                    tips=ExpansionTips(code_tip=code_tip, memory_tip=mem_tip),
                    require_all=False,
                )
            self.assertEqual(non_leaf.exception.status, "atomic-series-leaf-chain-invalid")

            # Missing locator on reopened leaf MUST fail closed.
            loc_path = w.locator_path("L1")
            saved_locator = loc_path.read_bytes()
            loc_path.unlink()
            refusal_missing = landed_chain_refusal(
                w.series,
                code_tip=code_tip,
                memory_tip=mem_tip,
                require_all=False,
                checkpoint=False,
            )
            self.assertIsNotNone(refusal_missing)
            assert refusal_missing is not None
            self.assertIn("locator-missing-on-reopen", refusal_missing)
            loc_path.write_bytes(saved_locator)

            # State B reserved (incomplete publication over tombstone) MUST fail closed.
            draft = w._build_leaf_contract(
                "L1", GenerationSpec(g1_c, g1_c, g1_m, g1_m, landed=False), lifecycle_id="LC-RES"
            )
            reserve_new_lifecycle_operation_location(
                draft,
                contract_text=contract_publication_text(draft.contract_path, draft),
                predecessor_contract=reopened,
            )
            refusal_reserved = landed_chain_refusal(
                w.series,
                code_tip=code_tip,
                memory_tip=mem_tip,
                require_all=False,
                checkpoint=False,
            )
            self.assertIsNotNone(refusal_reserved)
            assert refusal_reserved is not None
            self.assertIn("incomplete enclosure publication state", refusal_reserved)

    def test_off_tip_rewound_split_brain_missing_oid_and_deleted_branch_tips(self) -> None:
        """261128-LRL-L7 rewound exclusion, split-brain refusal, GC'd OID refusal, deleted refs."""

        with tempfile.TemporaryDirectory() as tmp:
            w = self._new_world(tmp)
            w.register_leaf("L1")
            b0_c, b0_m = w.tips()

            # Gen 0 on tip
            g0_c, g0_m = w.commit_on_master({"g0.txt": "0\n"}, {"g0.md": "0\n"}, "Gen 0 on tip")
            c0 = w.publish_live_generation("L1", GenerationSpec(b0_c, g0_c, b0_m, g0_m))
            r0, _ = w.archive_generation(c0, reopen_after=True)

            # Gen 1 on rewound side branches (both code & memory off tip)
            run_git(w.code, "checkout", "-q", "-b", "rewound", g0_c)
            rw_c = commit_files(w.code, {"rw.txt": "rw\n"}, "rewound code")
            run_git(w.code, "checkout", "-q", "ar/master")
            run_git(w.memory, "checkout", "-q", "-b", "rewound", g0_m)
            rw_m = commit_files(w.memory, {"rw.md": "rw\n"}, "rewound mem")
            run_git(w.memory, "checkout", "-q", "ar/master")

            c1 = w.publish_live_generation(
                "L1", GenerationSpec(g0_c, rw_c, g0_m, rw_m), successor_from=r0
            )
            r1, _ = w.archive_generation(c1, reopen_after=True)

            # Gen 2 live on tip from Gen 0
            g2_c, g2_m = w.commit_on_master({"g2.txt": "2\n"}, {"g2.md": "2\n"}, "Gen 2 on tip")
            c2 = w.publish_live_generation(
                "L1", GenerationSpec(g0_c, g2_c, g0_m, g2_m), successor_from=r1
            )
            w.archive_generation(c2)

            code_tip, mem_tip = w.tips()
            # Both-false Gen 1 cleanly excluded while Gen 0 behind it IS still walked and admitted!
            self.assertIsNone(
                landed_chain_refusal(
                    w.series,
                    code_tip=code_tip,
                    memory_tip=mem_tip,
                    require_all=True,
                    checkpoint=False,
                )
            )

            # Split-brain: code_tip descends from rw_c while mem_tip does not -> FAIL CLOSED!
            split_refusal = landed_chain_refusal(
                w.series,
                code_tip=rw_c,
                memory_tip=mem_tip,
                require_all=False,
                checkpoint=False,
            )
            self.assertIsNotNone(split_refusal)
            assert split_refusal is not None
            self.assertIn("split-brain", split_refusal)

            # Deleted branches on recorded tips still prove cleanly!
            run_git(w.code, "checkout", "-q", "main")
            run_git(w.code, "branch", "-D", "ar/master")
            run_git(w.memory, "checkout", "-q", "main")
            run_git(w.memory, "branch", "-D", "ar/master")
            self.assertIsNone(
                landed_chain_refusal(
                    w.series,
                    code_tip=code_tip,
                    memory_tip=mem_tip,
                    require_all=True,
                    checkpoint=False,
                )
            )

    def test_missing_oid_on_completed_archived_and_live_generations_fails_closed(self) -> None:
        """Unreadable/GC'd OID fails closed naming leaf, generation, side, and OID."""

        with tempfile.TemporaryDirectory() as tmp:
            w = self._new_world(tmp)
            w.register_leaf("L1")
            b0_c, b0_m = w.tips()
            ghost = "f" * 40
            c1 = w.publish_live_generation("L1", GenerationSpec(b0_c, ghost, b0_m, b0_m))
            reopened, _ = w.archive_generation(c1, reopen_after=True)
            g2_c, g2_m = w.commit_on_master({"g2.txt": "2\n"}, {"g2.md": "2\n"}, "Gen 2")
            w.publish_live_generation(
                "L1", GenerationSpec(b0_c, g2_c, b0_m, g2_m), successor_from=reopened
            )
            code_tip, mem_tip = w.tips()
            refusal = landed_chain_refusal(
                w.series,
                code_tip=code_tip,
                memory_tip=mem_tip,
                require_all=True,
                checkpoint=False,
            )
            self.assertIsNotNone(refusal)
            assert refusal is not None
            self.assertIn("L1@", refusal)
            self.assertIn(ghost, refusal)

            # Live completed leaf with missing OID also fails closed via leaf_landed_strict.
            live = load_contract(w.series.task_root / "enclosures" / "l1" / "series-contract.md")
            write_contract(
                live.contract_path,
                replace(live, code_commit=ghost, integrated_code_commit=ghost),
            )
            live_refusal = landed_chain_refusal(
                w.series,
                code_tip=code_tip,
                memory_tip=mem_tip,
                require_all=True,
                checkpoint=False,
            )
            self.assertIsNotNone(live_refusal)
            assert live_refusal is not None
            self.assertIn(ghost, live_refusal)

    def test_pull_request_archive_only_isolation_and_corrupt_archive_refusal(self) -> None:
        """PR Gen 1 authority comes strictly from Gen 1 archive; corrupt archive refuses."""

        with tempfile.TemporaryDirectory() as tmp:
            w = self._new_world(tmp, workflow="pull-request")
            w.register_leaf("L1")
            b0_c, b0_m = w.tips()

            # Gen 1 branch commit H1 published onto ar/master via exact PR merge (B0, H1)
            run_git(w.code, "checkout", "-q", "-b", "land-g1", b0_c)
            h1_c = commit_files(w.code, {"g1.txt": "1\n"}, "Gen 1 leaf")
            run_git(w.code, "checkout", "-q", "ar/master")
            run_git(w.code, "merge", "-q", "--no-ff", h1_c, "-m", "PR #1 Gen 1")
            pr1_c = run_git(w.code, "rev-parse", "ar/master")

            _, h1_m = w.commit_on_master(None, {"g1.md": "1\n"}, "Gen 1 mem")
            c1 = w.publish_live_generation(
                "L1",
                GenerationSpec(
                    b0_c,
                    h1_c,
                    b0_m,
                    h1_m,
                    integrate_authority=(b0_c, h1_c, b0_m, h1_m),
                ),
            )
            reopened, _ = w.archive_generation(c1, reopen_after=True)

            # Gen 2 is LIVE (addressable) with DIFFERENT commits and a poisoned live journal!
            h2_c, h2_m = w.commit_on_master({"g2.txt": "2\n"}, {"g2.md": "2\n"}, "Gen 2")
            live = w.publish_live_generation(
                "L1",
                GenerationSpec(
                    pr1_c,
                    h2_c,
                    h1_m,
                    h2_m,
                    integrate_authority=(pr1_c, h2_c, h1_m, h2_m),
                ),
                successor_from=reopened,
            )
            # Poison live integrate-operation.json to prove Gen 1 NEVER touches live store!
            live_journal = live.worktree_group / ".lifecycle" / "integrate-operation.json"
            live_journal.write_text(
                build_integrate_record(
                    live, code_source=pr1_c, code_candidate=h2_c
                ).model_dump_json(),
                encoding="utf-8",
            )
            code_tip, mem_tip = w.tips()
            self.assertIsNone(
                landed_chain_refusal(
                    w.series,
                    code_tip=code_tip,
                    memory_tip=mem_tip,
                    require_all=True,
                    checkpoint=False,
                )
            )

            # Missing archive authority on non-live generation refuses BEFORE catch-all!
            forged_archived = LandedLeafGeneration(
                key=GenerationKey("L1", "a" * 64),
                leaf_id="L1",
                contract=live,
                is_live=False,
                authority_from_archive=False,
            )
            with self.assertRaises(CorruptArchiveAuthorityError):
                publication_ranges([forged_archived], "code")

    def test_pull_request_missing_archive_journal_yields_none(self) -> None:
        """Missing Gen 1 integrate-operation.json yields None under ArchiveOnly isolation."""

        with tempfile.TemporaryDirectory() as tmp_miss:
            wm = self._new_world(tmp_miss, workflow="pull-request")
            wm.register_leaf("L1")
            b0_c, b0_m = wm.tips()
            run_git(wm.code, "checkout", "-q", "-b", "land-miss", b0_c)
            h1_c = commit_files(wm.code, {"m.txt": "1\n"}, "Gen 1 leaf")
            run_git(wm.code, "checkout", "-q", "ar/master")
            run_git(wm.code, "merge", "-q", "--no-ff", h1_c, "-m", "PR #1 Gen 1")
            pr1_c = run_git(wm.code, "rev-parse", "ar/master")
            _, h1_m = wm.commit_on_master(None, {"m.md": "1\n"}, "Gen 1 mem")
            c1 = wm.publish_live_generation("L1", GenerationSpec(b0_c, h1_c, b0_m, h1_m))
            reopened_m, _ = wm.archive_generation(c1, reopen_after=True)
            h2_c, h2_m = wm.commit_on_master({"m2.txt": "2\n"}, {"m2.md": "2\n"}, "Gen 2")
            wm.publish_live_generation(
                "L1",
                GenerationSpec(
                    pr1_c, h2_c, h1_m, h2_m, integrate_authority=(b0_c, h1_c, b0_m, h1_m)
                ),
                successor_from=reopened_m,
            )
            code_tip_m, mem_tip_m = wm.tips()
            # Even though Gen 2 live store holds (b0_c, h1_c), Gen 1 MUST NOT read live store
            # (ArchiveOnly); with no Gen 1 integrate-operation.json, Gen 1's archive authority
            # is None and exact-shape PR merge still checks only the archive's own authority.
            gens_m = expand_landed_leaf_generations(
                wm.series,
                exact_atomic_leaf_contracts(wm.series, require_all=True),
                tips=ExpansionTips(code_tip=code_tip_m, memory_tip=mem_tip_m),
                require_all=True,
            )
            archived_m = [g for g in gens_m.values() if not g.is_live]
            self.assertEqual(len(archived_m), 1)
            self.assertIsNone(archived_m[0].code_authority_range)
            self.assertEqual(publication_ranges(archived_m, "code"), ())

    def test_pull_request_corrupt_archive_journal_refuses(self) -> None:
        """Corrupt integrate-operation.json inside Gen 1 archive refuses before catch-all."""

        with tempfile.TemporaryDirectory() as tmp2:
            w2 = self._new_world(tmp2, workflow="pull-request")
            w2.register_leaf("L1")
            b0_c, b0_m = w2.tips()
            g1_c, g1_m = w2.commit_on_master({"a.txt": "1\n"}, {"a.md": "1\n"}, "g1")
            c1 = w2.publish_live_generation(
                "L1",
                GenerationSpec(
                    b0_c, g1_c, b0_m, g1_m, integrate_authority=(b0_c, g1_c, b0_m, g1_m)
                ),
            )
            reopened2, loc1 = w2.archive_generation(c1, reopen_after=True)
            assert loc1.terminalArchivePath is not None and loc1.terminalReceiptPath is not None
            # Corrupt Gen 1 archive's embedded integrate-operation.json and re-seal Gen 1's
            # locator+receipt BEFORE publishing Gen 2 so Gen 2 cryptographically binds to it
            # and exercises extract_archive_authority_ranges' corrupt-JSON refusal directly.
            arch_path = Path(loc1.terminalArchivePath)
            rcpt_path = Path(loc1.terminalReceiptPath)
            loc_path = w2.locator_path("L1")
            arch_data = json.loads(arch_path.read_text(encoding="utf-8"))
            for entry in arch_data["canonicalEntries"]:
                if entry["relativePath"].endswith("integrate-operation.json"):
                    entry["content"] = "{corrupt-integrate-json"
                    raw = entry["content"].encode("utf-8")
                    entry["sha256"] = hashlib.sha256(raw).hexdigest()
                    entry["sizeBytes"] = len(raw)
            new_arch = json.dumps(arch_data).encode("utf-8")
            arch_path.write_bytes(new_arch)
            new_sha = hashlib.sha256(new_arch).hexdigest()
            rcpt_data = json.loads(rcpt_path.read_text(encoding="utf-8"))
            rcpt_data["terminalArchiveSha256"] = new_sha
            rcpt_path.write_text(json.dumps(rcpt_data), encoding="utf-8")
            loc_data = json.loads(loc_path.read_text(encoding="utf-8"))
            loc_data["terminalArchiveSha256"] = new_sha
            loc_path.write_text(json.dumps(loc_data), encoding="utf-8")
            g2_c, g2_m = w2.commit_on_master({"b.txt": "2\n"}, {"b.md": "2\n"}, "g2")
            w2.publish_live_generation(
                "L1", GenerationSpec(g1_c, g2_c, g1_m, g2_m), successor_from=reopened2
            )
            code_tip2, mem_tip2 = w2.tips()
            refusal = landed_chain_refusal(
                w2.series,
                code_tip=code_tip2,
                memory_tip=mem_tip2,
                require_all=True,
                checkpoint=False,
            )
            self.assertIsNotNone(refusal)
            assert refusal is not None
            self.assertIn("corrupt integrate-operation.json", refusal)
            shutil.rmtree(tmp2, ignore_errors=True)
