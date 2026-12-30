"""Sibling consumer tests for multi-generation leaf reconstruction.

Covers ``application/knowledge_gate/landing.py`` (multi-gen history ownership, State A
reopened-in-flight ownership, archived crossing sync heads, off-tip exclusion, and tamper ->
RUN_INCOMPLETE) and ``application/knowledge_gate/document_staleness.py`` (per-generation
staleness attribution, canonical leaf_id deduplication, later confirmation clearing, off-tip
exclusion, and split-brain fail-closed uncomputable).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import cast

from agents_remember.application.knowledge_gate import KnowledgeGate
from agents_remember.application.knowledge_gate import document_staleness as ds
from agents_remember.application.knowledge_gate.landing import (
    RUN_INCOMPLETE,
    _master_history_ownership,
)
from agents_remember.memory.conversion.base import GitBaseConverter
from agents_remember.memory_quality.knowledge_validator.commit_route import (
    GitKnowledgeValidation,
)
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files import documents as kf_docs
from agents_remember.models.knowledge_files.records import DependentRecord
from agents_remember.worktrees.services import (
    LandingGateRequest,
    WorktreeServices,
    bind_worktree_services,
    reset_worktree_services,
)
from series_leaf_generations_test_support import (
    GenerationSpec,
    ReopenSeriesWorld,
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


def _history_json(leaf: str, *, closed: bool = True, note: str = "") -> str:
    return canonical_text(
        {"schema": "ar-history/v1", "leaf": leaf, "closed": closed, "rows": [], "note": note}
    )


def _commit_memory_with_index(repo: Path, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    mp = repo / kf_docs.LAYOUT_MARKER_PATH
    marker: dict[str, object] = json.loads(mp.read_bytes())
    links = kf_docs.dependent_link_index(
        (p.relative_to(repo).as_posix(), DependentRecord.model_validate_json(p.read_bytes()))
        for p in sorted(repo.glob("knowledge/dependents/*.json"))
    )
    marker.pop("dependent_links", None)
    if links is not None:
        marker["dependent_links"] = links
    mp.write_text(canonical_text(marker), encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "--allow-empty", "-m", msg)
    return run_git(repo, "rev-parse", "HEAD")


def _dependent_json(rec_id: str, doc: str, src: str, blob: str, confirmed_commit: str) -> str:
    return canonical_text(
        {
            "schema": "ar-dependent/v1",
            "id": rec_id,
            "revision": 1,
            "document": doc,
            "stands_on": [{"kind": "file", "path": src, "blob": blob}],
            "confirmed": {"task": "L0", "role": "curator", "commit": confirmed_commit},
            "origin": {"task": "MASTER", "leaf": "L0"},
        }
    )


class LandingHistoryOwnershipMultiGenTests(unittest.TestCase):
    """Multi-generation history ownership and crossing heads in knowledge_gate/landing.py."""

    def setUp(self) -> None:
        _bind_ports()
        self.addCleanup(reset_worktree_services)

    def _new_world(self, tmp: str) -> ReopenSeriesWorld:
        w = ReopenSeriesWorld(Path(tmp))
        self.addCleanup(w.cleanup)
        return w

    def test_multi_gen_and_state_a_history_owners_plus_gen1_crossing_head(self) -> None:
        """Gen 1 closed history, State A reopened-in-flight, Gen 2 attempt-2, and Gen 1 sync."""

        with tempfile.TemporaryDirectory() as tmp:
            w = self._new_world(tmp)
            w.register_leaf("L1")
            b0_c, b0_m = w.tips()

            # Upstream crossing branch publishes a foreign leaf's closed history; Gen 1 syncs it.
            run_git(w.memory, "checkout", "-q", "-b", "crossing", b0_m)
            cross_m = commit_files(
                w.memory,
                {"knowledge/history/CROSS.json": _history_json("CROSS", note="crossing")},
                "crossing history",
            )
            run_git(w.memory, "checkout", "-q", "ar/master")
            run_git(w.memory, "merge", "-q", "--no-ff", cross_m, "-m", "sync crossing")
            sync_head = run_git(w.memory, "rev-parse", "ar/master")
            sync1 = (
                {
                    "codeBaseFrom": b0_c,
                    "codeBaseTo": b0_c,
                    "codeHeadTo": b0_c,
                    "codeSourceTo": b0_c,
                    "memoryBaseFrom": b0_m,
                    "memoryBaseTo": sync_head,
                    "memoryHeadTo": sync_head,
                    "memorySourceTo": cross_m,
                },
            )

            # Gen 1 lands L1.json closed and archives + reopens (State A).
            g1_c, g1_m = w.commit_on_master(
                {"g1.txt": "1\n"},
                {"knowledge/history/L1.json": _history_json("L1", note="gen1")},
                "Gen 1 closes L1.json",
            )
            c1 = w.publish_live_generation("L1", GenerationSpec(b0_c, g1_c, b0_m, g1_m, sync1))
            reopened, gen1_loc = w.archive_generation(c1, reopen_after=True)

            # State A: L1 is reopened (unlanded live), yet Gen 1 owns BOTH L1.json and CROSS.json!
            req_state_a = LandingGateRequest(
                memory_repository=w.memory,
                memory_commit=g1_m,
                memory_bases=(b0_m,),
                code_repository=w.code,
                code_commit=g1_c,
                code_base=b0_c,
                series_contract=w.series.contract_path.as_posix(),
            )
            self.assertEqual(_master_history_ownership(req_state_a), [])

            # Gen 2 lands L1-attempt-2.json closed alongside archived Gen 1's L1.json & CROSS.json.
            g2_c, g2_m = w.commit_on_master(
                {"g2.txt": "2\n"},
                {"knowledge/history/L1-attempt-2.json": _history_json("L1", note="gen2")},
                "Gen 2 closes L1-attempt-2.json",
            )
            w.publish_live_generation(
                "L1", GenerationSpec(g1_c, g2_c, g1_m, g2_m), successor_from=reopened
            )
            req_gen2 = LandingGateRequest(
                memory_repository=w.memory,
                memory_commit=g2_m,
                memory_bases=(b0_m,),
                code_repository=w.code,
                code_commit=g2_c,
                code_base=b0_c,
                series_contract=w.series.contract_path.as_posix(),
            )
            self.assertEqual(_master_history_ownership(req_gen2), [])

            # Tampering Gen 1 archive must fail closed as RUN_INCOMPLETE in landing.py.
            assert gen1_loc.terminalArchivePath is not None
            archive_path = Path(gen1_loc.terminalArchivePath)
            archive_path.write_text(
                archive_path.read_text(encoding="utf-8") + " ", encoding="utf-8"
            )
            findings = _master_history_ownership(req_gen2)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].code, RUN_INCOMPLETE)

    def test_off_tip_excluded_gen1_contributes_no_history_owner_or_crossing_head(self) -> None:
        """Excluded rewound Gen 1 must not own a fabricated history file on master."""

        with tempfile.TemporaryDirectory() as tmp:
            w = self._new_world(tmp)
            w.register_leaf("L1")
            b0_c, b0_m = w.tips()

            # Rewound off-tip Gen 1 on side branches closes L1.json
            run_git(w.code, "checkout", "-q", "-b", "rewound", b0_c)
            rw_c = commit_files(w.code, {"rw.txt": "rw\n"}, "rewound code")
            run_git(w.code, "checkout", "-q", "ar/master")
            run_git(w.memory, "checkout", "-q", "-b", "rewound", b0_m)
            rw_m = commit_files(
                w.memory,
                {"knowledge/history/L1.json": _history_json("L1", note="off-tip")},
                "rewound mem",
            )
            run_git(w.memory, "checkout", "-q", "ar/master")
            c1 = w.publish_live_generation("L1", GenerationSpec(b0_c, rw_c, b0_m, rw_m))
            reopened, _ = w.archive_generation(c1, reopen_after=True)

            # Live Gen 2 lands on ar/master without L1.json; then a hand commit copies L1.json!
            g2_c, g2_m = w.commit_on_master({"g2.txt": "2\n"}, {"note.md": "2\n"}, "Gen 2")
            w.publish_live_generation(
                "L1", GenerationSpec(b0_c, g2_c, b0_m, g2_m), successor_from=reopened
            )
            _, forged_m = w.commit_on_master(
                None,
                {"knowledge/history/L1.json": _history_json("L1", note="off-tip")},
                "forged copy of off-tip history",
            )
            req = LandingGateRequest(
                memory_repository=w.memory,
                memory_commit=forged_m,
                memory_bases=(b0_m,),
                code_repository=w.code,
                code_commit=g2_c,
                code_base=b0_c,
                series_contract=w.series.contract_path.as_posix(),
            )
            findings = _master_history_ownership(req)
            self.assertTrue(findings, "excluded off-tip Gen 1 must not own master history")


class DocumentStalenessMultiGenTests(unittest.TestCase):
    """Multi-generation master-end staleness attribution in document_staleness.py."""

    def setUp(self) -> None:
        _bind_ports()
        self.addCleanup(reset_worktree_services)

    def _init_staleness_world(self, tmp: str) -> tuple[ReopenSeriesWorld, str, str, str]:
        """Create a world with 3 dependent docs: PRE (pre-stale), GEN1 (repaired->staled), BOTH."""

        w = ReopenSeriesWorld(Path(tmp))
        self.addCleanup(w.cleanup)
        w.register_leaf("L1")

        # Initial code files on main & ar/master
        run_git(w.code, "checkout", "-q", "main")
        c0 = commit_files(
            w.code,
            {
                "src/pre.py": "v1\n",
                "docs/pre.md": "# pre\n",
                "src/g1.py": "v1\n",
                "docs/g1.md": "# g1\n",
                "src/both.py": "v1\n",
                "docs/both.md": "# both\n",
            },
            "initial sources",
        )
        # Mutate src/pre.py immediately so docs/pre.md is ALREADY stale before Gen 1!
        c_pre = commit_files(w.code, {"src/pre.py": "v2-pre\n"}, "make pre already stale")
        run_git(w.code, "branch", "-f", "ar/master", c_pre)

        blob_pre = run_git(w.code, "hash-object", "src/pre.py")
        # Link pre.md to the OLD blob from c0 so pre.md is stale at c_pre!
        old_pre_blob = run_git(w.code, "rev-parse", f"{c0}:src/pre.py")
        self.assertNotEqual(blob_pre, old_pre_blob)
        blob_g1 = run_git(w.code, "hash-object", "src/g1.py")
        blob_both = run_git(w.code, "hash-object", "src/both.py")

        run_git(w.memory, "checkout", "-q", "main")
        m0 = _commit_memory_with_index(
            w.memory,
            {
                kf_docs.record_path("dependent", "DPD-PRE001", "pre"): _dependent_json(
                    "DPD-PRE001", "docs/pre.md", "src/pre.py", old_pre_blob, c0
                ),
                kf_docs.record_path("dependent", "DPD-GEN001", "g1"): _dependent_json(
                    "DPD-GEN001", "docs/g1.md", "src/g1.py", blob_g1, c_pre
                ),
                kf_docs.record_path("dependent", "DPD-BTH001", "both"): _dependent_json(
                    "DPD-BTH001", "docs/both.md", "src/both.py", blob_both, c_pre
                ),
            },
            "initial dependents",
        )
        run_git(w.memory, "branch", "-f", "ar/master", m0)
        w.update_series(code_base_commit=c_pre, memory_base_commit=m0)
        return w, c_pre, m0, old_pre_blob

    def test_gen1_attribution_dedup_pre_stale_named_only_and_confirmation_clearing(self) -> None:
        """Gen 1 stale attribution, pre-stale named-only, dedup L1, and confirmation clearing."""

        with tempfile.TemporaryDirectory() as tmp:
            w, b0_c, b0_m, _old_pre = self._init_staleness_world(tmp)

            # Gen 1 mutates src/g1.py and src/both.py (leaving docs/g1.md & docs/both.md stale).
            run_git(w.code, "checkout", "-q", "ar/master")
            g1_c = commit_files(
                w.code, {"src/g1.py": "v2-g1\n", "src/both.py": "v2-g1\n"}, "Gen 1 edits g1+both"
            )
            run_git(w.memory, "checkout", "-q", "ar/master")
            g1_m = _commit_memory_with_index(w.memory, {"memory.md": "# g1\n"}, "Gen 1 mem")
            c1 = w.publish_live_generation("L1", GenerationSpec(b0_c, g1_c, b0_m, g1_m))
            reopened, _ = w.archive_generation(c1, reopen_after=True)

            # Master base advances past Gen 1 (simulating sync/checkpoint base at g1_c, g1_m)
            # so docs/g1.md and docs/both.md are stale at BOTH master base and tip!
            # Gen 2 edits src/both.py again (both gens stale docs/both.md) and touches docs/g1.md not.
            run_git(w.code, "checkout", "-q", "ar/master")
            g2_c = commit_files(w.code, {"src/both.py": "v3-g2\n"}, "Gen 2 edits both")
            run_git(w.memory, "checkout", "-q", "ar/master")
            # Re-confirm docs/both.md before Gen 2? No — leave stale so Gen 1 attributes BOTH;
            # also make a fresh commit where Gen 2 re-stales docs/both.md after interim confirm.
            blob_both_g1 = run_git(w.code, "rev-parse", f"{g1_c}:src/both.py")
            g1_confirm_m = _commit_memory_with_index(
                w.memory,
                {
                    kf_docs.record_path("dependent", "DPD-BTH001", "both"): _dependent_json(
                        "DPD-BTH001", "docs/both.md", "src/both.py", blob_both_g1, g1_c
                    )
                },
                "interim confirm before gen2",
            )
            g2_m = _commit_memory_with_index(w.memory, {"memory.md": "# g2\n"}, "Gen 2 mem")
            w.publish_live_generation(
                "L1", GenerationSpec(g1_c, g2_c, g1_confirm_m, g2_m), successor_from=reopened
            )

            # Evaluate master-end staleness with base at (g1_c, g1_m):
            # - docs/pre.md was already stale before Gen 1 -> named-only (already_stale)
            # - docs/g1.md was made stale by archived Gen 1 -> refused & attributed to canonical "L1"
            # - docs/both.md was made stale by Gen 1 & Gen 2 -> deduplicated to ("L1",)
            req = LandingGateRequest(
                memory_repository=w.memory,
                memory_commit=g2_m,
                memory_bases=(g1_m,),
                code_repository=w.code,
                code_commit=g2_c,
                code_base=g1_c,
                series_contract=w.series.contract_path.as_posix(),
                master_end=True,
            )
            res = ds.document_staleness(req, full=True)
            self.assertIsNone(res.uncomputable)
            self.assertEqual(res.already_stale, ("docs/pre.md",))
            self.assertIn("docs/g1.md", res.made_stale_by_leaf)
            self.assertIn("docs/both.md", res.made_stale_by_leaf)
            by_id = dict(res.made_stale_by_leaf_ids)
            self.assertEqual(by_id["docs/g1.md"], ("L1",))
            self.assertEqual(by_id["docs/both.md"], ("L1",))

            # Later confirmation descending from Gen 1's landed code commit clears docs/g1.md!
            g1_blob_tip = run_git(w.code, "rev-parse", f"{g2_c}:src/g1.py")
            confirmed_m = _commit_memory_with_index(
                w.memory,
                {
                    kf_docs.record_path("dependent", "DPD-GEN001", "g1"): _dependent_json(
                        "DPD-GEN001", "docs/g1.md", "src/g1.py", g1_blob_tip, g2_c
                    )
                },
                "confirm g1 after Gen 1",
            )
            req_confirmed = LandingGateRequest(
                memory_repository=w.memory,
                memory_commit=confirmed_m,
                memory_bases=(g1_m,),
                code_repository=w.code,
                code_commit=g2_c,
                code_base=g1_c,
                series_contract=w.series.contract_path.as_posix(),
                master_end=True,
            )
            res_confirmed = ds.document_staleness(req_confirmed, full=True)
            self.assertNotIn("docs/g1.md", res_confirmed.documents)

    def test_split_brain_archived_gen1_fails_closed_as_uncomputable(self) -> None:
        """Split-brain archived Gen 1 raises ValueError -> DocumentStaleness.uncomputable."""

        with tempfile.TemporaryDirectory() as tmp:
            w, b0_c, b0_m, _ = self._init_staleness_world(tmp)
            # Gen 1 lands code on ar/master, memory on a side branch (split-brain at ar/master tip!)
            run_git(w.code, "checkout", "-q", "ar/master")
            g1_c = commit_files(w.code, {"src/g1.py": "v2\n"}, "Gen 1 code on master")
            run_git(w.memory, "checkout", "-q", "-b", "off-mem", b0_m)
            off_m = _commit_memory_with_index(w.memory, {"memory.md": "# off\n"}, "Gen 1 off mem")
            run_git(w.memory, "checkout", "-q", "ar/master")

            c1 = w.publish_live_generation("L1", GenerationSpec(b0_c, g1_c, b0_m, off_m))
            reopened, _ = w.archive_generation(c1, reopen_after=True)
            g2_c, g2_m = w.commit_on_master({"x.txt": "x\n"}, {"x.md": "x\n"}, "Gen 2")
            w.publish_live_generation(
                "L1", GenerationSpec(g1_c, g2_c, b0_m, g2_m), successor_from=reopened
            )

            req = LandingGateRequest(
                memory_repository=w.memory,
                memory_commit=g2_m,
                memory_bases=(b0_m,),
                code_repository=w.code,
                code_commit=g2_c,
                code_base=b0_c,
                series_contract=w.series.contract_path.as_posix(),
                master_end=True,
            )
            res = ds.document_staleness(req, full=True)
            self.assertIsNotNone(res.uncomputable)
            assert res.uncomputable is not None
            self.assertIn("split-brain", res.uncomputable)
