"""Cryptographic, confinement, symlink, cycle, and identity tamper tests for archive chains."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import cast

from agents_remember.application.knowledge_gate import KnowledgeGate
from agents_remember.memory.conversion.base import GitBaseConverter
from agents_remember.memory_quality.knowledge_validator.commit_route import (
    GitKnowledgeValidation,
)
from agents_remember.models.lifecycles.enclosure import (
    TerminalEnclosureArchive,
    TerminalEnclosurePredecessor,
)
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_binding import (
    confined_contract_path,
    locator_id,
)
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_location_errors import (
    LifecycleOperationLocationError,
)
from agents_remember.worktrees.queue.closeout_queue import CloseoutQueueError
from agents_remember.worktrees.series_chain import ExpansionTips, expand_landed_leaf_generations
from agents_remember.worktrees.series_chain.archive_verification import (
    LeafWalkContext,
    verify_archive_manifest_entry,
    verify_archived_leaf_identity,
)
from agents_remember.worktrees.series_chain.leaf_generations import _process_predecessor_hop
from agents_remember.worktrees.series_closeout import landed_chain_refusal
from agents_remember.worktrees.series_leaf_contracts import exact_atomic_leaf_contracts
from agents_remember.worktrees.services import (
    WorktreeServices,
    bind_worktree_services,
    reset_worktree_services,
)
from agents_remember.worktrees.worktree_contract import load_contract
from series_leaf_generations_test_support import GenerationSpec, ReopenSeriesWorld


def _bind_ports() -> None:
    bind_worktree_services(
        WorktreeServices(
            memory_quality=cast(object, None),  # type: ignore[arg-type]
            citation_guard=cast(object, None),  # type: ignore[arg-type]
            knowledge_validation=GitKnowledgeValidation(base_converter=GitBaseConverter()),
            knowledge_gate=KnowledgeGate(),
        )
    )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _setup_two_gen_world(
    tmp: str,
) -> tuple[ReopenSeriesWorld, Path, Path, Path]:
    """Create a valid 2-gen reopened leaf (Gen 1 archived, Gen 2 addressable live)."""

    w = ReopenSeriesWorld(Path(tmp))
    w.register_leaf("L1")
    b0_c, b0_m = w.tips()
    g1_c, g1_m = w.commit_on_master({"g1.txt": "1\n"}, {"g1.md": "1\n"}, "Gen 1")
    c1 = w.publish_live_generation("L1", GenerationSpec(b0_c, g1_c, b0_m, g1_m))
    reopened, gen1_locator = w.archive_generation(c1, reopen_after=True)
    assert gen1_locator.terminalArchivePath is not None
    assert gen1_locator.terminalReceiptPath is not None
    g2_c, g2_m = w.commit_on_master({"g2.txt": "2\n"}, {"g2.md": "2\n"}, "Gen 2")
    w.publish_live_generation("L1", GenerationSpec(g1_c, g2_c, g1_m, g2_m), successor_from=reopened)
    return (
        w,
        w.locator_path("L1"),
        Path(gen1_locator.terminalArchivePath),
        Path(gen1_locator.terminalReceiptPath),
    )


def _walk_ctx_and_pred(
    w: ReopenSeriesWorld, loc_path: Path
) -> tuple[LeafWalkContext, TerminalEnclosurePredecessor]:
    loc_data = json.loads(loc_path.read_text(encoding="utf-8"))
    pred = TerminalEnclosurePredecessor.model_validate(loc_data["predecessorTerminal"])
    leaf = load_contract(w.task_root / "enclosures" / "l1" / "series-contract.md")
    confined = confined_contract_path(w.coord, leaf.contract_path)
    code_tip, mem_tip = w.tips()
    ctx = LeafWalkContext(
        series=w.series,
        leaf=leaf,
        coordination_root=w.coord,
        confined_contract=confined,
        expected_locator_id=locator_id(confined),
        tips=ExpansionTips(code_tip=code_tip, memory_tip=mem_tip),
    )
    return ctx, pred


class ArchiveChainTamperTests(unittest.TestCase):
    """Fail-closed tamper suite asserting each exact verification guard directly."""

    def setUp(self) -> None:
        _bind_ports()
        self.addCleanup(reset_worktree_services)

    def _assert_refused(
        self,
        w: ReopenSeriesWorld,
        *,
        expected_status: str,
        expected_fragment: str = "",
    ) -> str:
        code_tip, mem_tip = w.tips()
        contracts = exact_atomic_leaf_contracts(w.series, require_all=False)
        with self.assertRaises(CloseoutQueueError) as exc:
            expand_landed_leaf_generations(
                w.series,
                contracts,
                tips=ExpansionTips(code_tip=code_tip, memory_tip=mem_tip),
                require_all=False,
            )
        self.assertEqual(exc.exception.status, expected_status)
        if expected_fragment:
            self.assertIn(expected_fragment, exc.exception.detail)
        refusal = landed_chain_refusal(
            w.series,
            code_tip=code_tip,
            memory_tip=mem_tip,
            require_all=False,
            checkpoint=False,
        )
        self.assertIsNotNone(refusal)
        return exc.exception.detail

    def test_archive_digest_missing_unreadable_and_symlink_escape_refuse(self) -> None:
        cases = (
            ("digest-mismatch", "SHA-256 digest"),
            ("missing-archive", "is missing"),
            ("missing-receipt", "is missing"),
            ("unreadable-archive-json", "SHA-256 digest"),
            ("unreadable-receipt-json", "ValidationError"),
            ("symlink-archive-escape", "escapes its canonical external address"),
        )
        for case, expected_fragment in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                w, _loc, archive_path, receipt_path = _setup_two_gen_world(tmp)
                self.addCleanup(w.cleanup)
                if case == "digest-mismatch":
                    archive_path.write_text(
                        archive_path.read_text(encoding="utf-8") + " ", encoding="utf-8"
                    )
                elif case == "missing-archive":
                    archive_path.unlink()
                elif case == "missing-receipt":
                    receipt_path.unlink()
                elif case == "unreadable-archive-json":
                    archive_path.write_text("{broken", encoding="utf-8")
                elif case == "unreadable-receipt-json":
                    receipt_path.write_text("{broken", encoding="utf-8")
                elif case == "symlink-archive-escape":
                    escaped = Path(tmp) / "outside.json"
                    escaped.write_bytes(archive_path.read_bytes())
                    archive_path.unlink()
                    os.symlink(escaped, archive_path)
                self._assert_refused(
                    w,
                    expected_status="atomic-series-leaf-chain-invalid",
                    expected_fragment=expected_fragment,
                )

    def test_per_hop_identity_and_manifest_binding_guards_fire_directly(self) -> None:
        """Each per-hop verification guard fires directly even when outer archive SHA matches."""

        def mutate_leaf_id(arch: dict[str, object]) -> None:
            text = str(arch["contractText"]).replace("leaf_id: L1", "leaf_id: L999", 1)
            arch["contractText"] = text
            arch["contractSha256"] = _sha256_bytes(text.encode("utf-8"))

        def mutate_kind(arch: dict[str, object]) -> None:
            text = str(arch["contractText"]).replace("kind: leaf", "kind: series", 1)
            arch["contractText"] = text
            arch["contractSha256"] = _sha256_bytes(text.encode("utf-8"))

        def mutate_parent(arch: dict[str, object]) -> None:
            text = str(arch["contractText"]).replace(
                "261229_demo-reopen/series-contract.md",
                "other_master/series-contract.md",
                1,
            )
            arch["contractText"] = text
            arch["contractSha256"] = _sha256_bytes(text.encode("utf-8"))

        def mutate_manifest(arch: dict[str, object]) -> None:
            entries = cast(list[dict[str, object]], arch["canonicalEntries"])
            for entry in entries:
                if entry["relativePath"] == "enclosure-manifest.json":
                    content = str(entry["content"]) + " "
                    raw = content.encode("utf-8")
                    entry["content"] = content
                    entry["sha256"] = _sha256_bytes(raw)
                    entry["sizeBytes"] = len(raw)

        cases: tuple[tuple[str, Callable[[dict[str, object]], None], str], ...] = (
            ("wrong-leaf-id", mutate_leaf_id, "cleanup request identity is inconsistent"),
            ("wrong-kind-series", mutate_kind, "cleanup request identity is inconsistent"),
            ("wrong-parent-contract", mutate_parent, "cleanup request identity is inconsistent"),
            ("manifest-digest-mismatch", mutate_manifest, "manifest entry contradicts"),
        )
        for name, mutator, fragment in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                w, loc_path, archive_path, receipt_path = _setup_two_gen_world(tmp)
                self.addCleanup(w.cleanup)
                arch_data = json.loads(archive_path.read_text(encoding="utf-8"))
                mutator(arch_data)
                new_bytes = json.dumps(arch_data).encode("utf-8")
                archive_path.write_bytes(new_bytes)
                new_sha = _sha256_bytes(new_bytes)
                rcpt_data = json.loads(receipt_path.read_text(encoding="utf-8"))
                rcpt_data["terminalArchiveSha256"] = new_sha
                receipt_path.write_text(json.dumps(rcpt_data), encoding="utf-8")
                ctx, pred = _walk_ctx_and_pred(w, loc_path)
                updated_pred = pred.model_copy(update={"terminalArchiveSha256": new_sha})
                with self.assertRaises(CloseoutQueueError) as exc:
                    _process_predecessor_hop(ctx, updated_pred, set())
                self.assertEqual(exc.exception.status, "atomic-series-leaf-chain-invalid")
                self.assertIn(fragment, exc.exception.detail)

        # Direct verification of verify_archived_leaf_identity & verify_archive_manifest_entry
        with tempfile.TemporaryDirectory() as tmp_id:
            w, loc_path, archive_path, _rcpt = _setup_two_gen_world(tmp_id)
            self.addCleanup(w.cleanup)
            ctx, _pred = _walk_ctx_and_pred(w, loc_path)
            archive = TerminalEnclosureArchive.model_validate_json(archive_path.read_bytes())
            # Valid archive passes both checks cleanly
            verify_archive_manifest_entry(w.coord, archive)
            # Contradicting leaf_id or kind or parent_contract_path fails identity check
            bad_contract = load_contract(w.task_root / "enclosures" / "l1" / "series-contract.md")
            for field, bad_val in (
                ("leaf_id", "L999"),
                ("kind", "series"),
                ("parent_contract_path", w.task_root / "other-series.md"),
            ):
                with (
                    self.subTest(identity_field=field),
                    self.assertRaises(LifecycleOperationLocationError),
                ):
                    verify_archived_leaf_identity(
                        ctx,
                        archive,
                        replace(bad_contract, **{field: bad_val}),  # type: ignore[arg-type]
                    )

    def test_receipt_confinement_cycle_and_live_locator_tamper_refuse(self) -> None:
        """Receipt mismatch, escaped paths, cycle, and live locator tamper refuse."""

        with tempfile.TemporaryDirectory() as tmp:
            w, loc_path, archive_path, receipt_path = _setup_two_gen_world(tmp)
            self.addCleanup(w.cleanup)
            saved_loc = loc_path.read_bytes()
            saved_rcpt = receipt_path.read_bytes()

            # Receipt binding mismatch directly triggers predecessor receipt check
            rcpt = json.loads(saved_rcpt.decode("utf-8"))
            rcpt["bindingFingerprint"] = "9" * 64
            receipt_path.write_text(json.dumps(rcpt), encoding="utf-8")
            self._assert_refused(
                w,
                expected_status="atomic-series-leaf-chain-invalid",
                expected_fragment="receipt disagrees",
            )
            receipt_path.write_bytes(saved_rcpt)

            # Live locator identity tamper (wrong worktreeGroup)
            bad_id = json.loads(saved_loc.decode("utf-8"))
            bad_id["worktreeGroup"] = (
                w.coord / "worktrees" / w.repo_name / "wrong-group"
            ).as_posix()
            loc_path.write_text(json.dumps(bad_id), encoding="utf-8")
            self._assert_refused(
                w,
                expected_status="atomic-series-leaf-chain-invalid",
                expected_fragment="live locator identity verification failed",
            )

            # Unreadable live locator
            loc_path.write_text("{corrupt-locator", encoding="utf-8")
            self._assert_refused(
                w,
                expected_status="atomic-series-leaf-contract-unreadable",
                expected_fragment="unreadable",
            )
            loc_path.write_bytes(saved_loc)

            # Direct cycle, path escape, and unreadable archive JSON (with matching SHA)
            ctx, pred = _walk_ctx_and_pred(w, loc_path)
            with self.assertRaises(CloseoutQueueError) as cyc:
                _process_predecessor_hop(ctx, pred, {pred.publicationRequestId})
            self.assertIn("predecessor cycle", cyc.exception.detail)

            escaped_archive = pred.model_copy(
                update={"terminalArchivePath": (Path(tmp) / "outside.json").as_posix()}
            )
            with self.assertRaises(CloseoutQueueError) as esc:
                _process_predecessor_hop(ctx, escaped_archive, set())
            self.assertIn("escapes its canonical external address", esc.exception.detail)

            escaped_wt = pred.model_copy(
                update={"worktreeGroup": (Path(tmp) / "outside-wt").as_posix()}
            )
            with self.assertRaises(CloseoutQueueError) as wt_esc:
                _process_predecessor_hop(ctx, escaped_wt, set())
            self.assertIn(
                "outside the configured repository worktree boundary", wt_esc.exception.detail
            )

            bad_json = b"{broken-archive-json"
            archive_path.write_bytes(bad_json)
            bad_pred = pred.model_copy(update={"terminalArchiveSha256": _sha256_bytes(bad_json)})
            with self.assertRaises(CloseoutQueueError) as bad_arch:
                _process_predecessor_hop(ctx, bad_pred, set())
            self.assertIn("ValidationError", bad_arch.exception.detail)
