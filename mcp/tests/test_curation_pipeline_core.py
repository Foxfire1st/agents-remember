"""Deterministic proofs for the in-process guided-curation core (Phase ports and assembly).

Every case runs against a real temporary directory or a pure value, never a live seat, model,
network or GPU: the ported pipeline is exercised through its public entry points only.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from agents_remember.application.curation_pipeline import orchestrator as orchestrator_module
from agents_remember.application.curation_pipeline.ar_bridge import (
    InProcessARBridge,
    _BridgeStats,
    _normalize_citation_fix,
    registered_item_kinds,
)
from agents_remember.application.curation_pipeline.assembler import (
    HandoffDraft,
    PatchCall,
    apply_repair_patch_guarded,
    sanitize_and_validate_strict_handoff,
    sanitize_new_record_admission_criteria,
    sync_attached_invariant_covers,
    sync_family_member_routes,
    validate_repair_patch_keys,
)
from agents_remember.application.curation_pipeline.backends.protocol import CurationModelBackend
from agents_remember.application.curation_pipeline.card_editor import (
    check_overview_citations_at_end,
    extract_headings,
    relocate_overview_r80_7_citations,
    separate_glued_citation_headers,
    wrap_newly_headerless_3col_citation_rows,
)
from agents_remember.application.curation_pipeline.card_slicer import build_focused_large_card_view
from agents_remember.application.curation_pipeline.config import (
    SUPPORTED_ITEM_KINDS,
    HarnessAbort,
    PipelineARSettings,
    PipelineConfig,
    PipelineLLMSettings,
    StopReason,
)
from agents_remember.application.curation_pipeline.model_calls import (
    ModelCallSpec,
    PipelineModelClient,
    PromptTokenGate,
)
from agents_remember.application.curation_pipeline.orchestrator import OutputPaths
from agents_remember.application.curation_pipeline.phases.context import PhaseRun
from agents_remember.application.curation_pipeline.phases.phase0_prep import (
    Phase0State,
    run_phase0,
)
from agents_remember.application.curation_pipeline.phases.phase1_cards import (
    _review_card_chunks,
)
from agents_remember.application.curation_pipeline.phases.phase1_repair import CardReviewCall
from agents_remember.application.curation_pipeline.phases.phase2_knowledge import (
    InvariantInputs,
    Phase2Result,
    _merge_covers,
    enforce_quote_grounding,
    run_phase2b_single_invariant,
)
from agents_remember.application.curation_pipeline.phases.phase2_support import (
    _sanitize_keep,
    split_hunks_realization_vs_proof,
)
from agents_remember.application.curation_pipeline.phases.phase3_dependents import (
    collect_dependent_targets,
    run_phase3,
    sanitize_dependent_record,
)
from agents_remember.application.curation_pipeline.phases.phase4_commit import (
    _VALID_EFFECTS as PHASE4_VALID_EFFECTS,
)
from agents_remember.application.curation_pipeline.phases.phase4_commit import (
    align_kb_revision_kept_rows,
)
from agents_remember.application.curation_pipeline.phases.phase5_gates import _quality_eligible
from agents_remember.application.curation_pipeline.phases.phase5_repair import sanitize_mqc_value
from agents_remember.application.curation_pipeline.prompt_requests import (
    Phase3DependentPromptRequest,
)
from agents_remember.application.curation_pipeline.prompts import build_phase3_dependent_prompt
from agents_remember.application.curation_pipeline.provenance import (
    ProvenanceItem,
    ProvenanceLedger,
)
from agents_remember.application.curation_pipeline.test_scan import (
    is_test_file,
    scan_test_files,
)
from agents_remember.models.curation_pipeline import LLMCallResult
from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS
from test_closeout_queue import MASTER_B, REPO, QueueFixture


class _ConfigCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def config(self, **overrides: Any) -> PipelineConfig:
        base: dict[str, Any] = {
            "contract_path": self.root / "contract.md",
            "code_root": self.root / "code",
            "memory_root": self.root / "memory",
            "out_dir": self.root / "out",
            "config_path": self.root / "settings.toml",
            "ar": PipelineARSettings(repo_id="agents-remember"),
        }
        base.update(overrides)
        return PipelineConfig(**base)

    def stub_p0(self, file_diffs: dict[str, str] | None = None) -> Phase0State:
        diffs = dict(file_diffs or {})
        return Phase0State(
            leaf_id="L1",
            task_doc_ref={"repository": "r", "path": "t.json"},
            task_doc_rel_str="t.json",
            base_commit="abc",
            skill_docs={},
            static_system_prompt="sys",
            initial_bundle={},
            post_fix_bundle={},
            pass1_repairs_count=0,
            pass1_citation_fix={},
            file_diffs=diffs,
            changed_files=sorted(diffs),
            discovered_tests={},
            verified_test_nodeids={},
            t_prep_s=0.0,
        )


class PipelineConfigTests(_ConfigCase):
    def test_config_paths_authorization_and_stop_reasons(self) -> None:
        with self.assertRaisesRegex(ValueError, "code_root must be an absolute"):
            self.config(code_root=Path("relative/code"))
        with self.assertRaisesRegex(ValueError, "authorization_ref"):
            self.config(authorization_ref="   ")
        self.assertEqual(StopReason.CLOSED.value, "closed")
        self.assertEqual(str(StopReason.BACKEND_ERROR.value), "backend_error")
        self.assertEqual(PHASE4_VALID_EFFECTS, frozenset(ADMITTED_EFFECT_LABELS))
        paths = OutputPaths(self.root / "out")
        self.assertEqual(
            {paths.llm_calls.name, paths.provenance.name, paths.handoff.name},
            {"llm_calls.jsonl", "run_provenance.json", "handoff.json"},
        )
        self.assertTrue(
            all(
                p.parent == self.root / "out"
                for p in (paths.llm_calls, paths.provenance, paths.handoff)
            )
        )


class TestScanTests(_ConfigCase):
    def test_python_js_discovery_and_path_detection(self) -> None:
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_alpha.py").write_text(
            "def test_one():\n    pass\nclass TestTwo:\n    def test_nested(self):\n        pass\n",
            encoding="utf-8",
        )
        (self.root / "src").mkdir()
        (self.root / "src" / "app.test.ts").write_text(
            "it('renders', () => {});\ntest(\"parses\", () => {});\n", encoding="utf-8"
        )
        found = scan_test_files(self.root, ["tests/test_alpha.py", "src/app.test.ts", "src/app.py"])
        self.assertIn(
            "tests/test_alpha.py::test_one", {i.nodeid for i in found["tests/test_alpha.py"]}
        )
        self.assertIn('src/app.test.ts::"renders"', {i.nodeid for i in found["src/app.test.ts"]})
        self.assertNotIn("src/app.py", found)
        self.assertTrue(is_test_file("mcp/tests/test_example.py"))
        self.assertTrue(is_test_file("src/feature_test.py"))
        self.assertTrue(is_test_file("web/app.test.ts"))
        self.assertFalse(is_test_file("src/app.py"))


class ArBridgeRegistryTests(unittest.TestCase):
    def test_the_bridge_routes_exactly_the_supported_worklist_kinds(self) -> None:
        self.assertEqual(registered_item_kinds(), set(SUPPORTED_ITEM_KINDS))
        self.assertEqual(len(registered_item_kinds()), 15)


class RepairPatchTests(_ConfigCase):
    def draft(self) -> HandoffDraft:
        return HandoffDraft(
            entries=[{"id": "handoff:one", "kind": "realizes", "invariant": "INV-AAAAAA"}],
            records=[{"key": "inv-aaaaaa", "id": "INV-AAAAAA"}],
            history=[{"subject": "INV-AAAAAA", "disposition": "changed", "effect": "clarify"}],
        )

    def test_patch_validation_rejects_blank_keys_and_non_list_sections(self) -> None:
        with self.subTest("blank id"):
            errors = validate_repair_patch_keys({"upsert_entries": [{"id": "  "}]})
            self.assertEqual(len(errors), 1)
            self.assertIn("missing required non-empty 'id'", errors[0])
        with self.subTest("non-list sections"):
            errors = validate_repair_patch_keys({"upsert_entries": 42, "remove_entry_ids": "bad"})
            self.assertEqual(len(errors), 2)
            self.assertIn("must be a list", errors[0])

    def test_disposition_flip_ban_blocks_direct_padded_and_remove_then_reupsert(self) -> None:
        call = PatchCall(
            call_id="call-1", phase="phase4_repair", prompt_sha256="abc", reasoning="repair"
        )
        with self.subTest("direct flip blocked"):
            res = apply_repair_patch_guarded(
                self.draft(),
                {"upsert_history": [{"subject": " INV-AAAAAA ", "disposition": "moved"}]},
                ProvenanceLedger(),
                call,
            )
            self.assertFalse(res.applied)
            self.assertEqual(res.unauthorized_flips, [("INV-AAAAAA", "changed", "moved")])
            self.assertIn("blocked_repair_flip", res.requested_rejudgments[0]["trigger"])
        with self.subTest("multi-round remove then reupsert blocked via baseline"):
            draft = self.draft()
            ledger = ProvenanceLedger()
            step1 = apply_repair_patch_guarded(
                draft, {"remove_history_subjects": ["INV-AAAAAA"]}, ledger, call
            )
            self.assertTrue(step1.applied)
            step2 = apply_repair_patch_guarded(
                draft,
                {"upsert_history": [{"subject": "INV-AAAAAA", "disposition": "no_impact"}]},
                ledger,
                call,
            )
            self.assertFalse(step2.applied)
            self.assertEqual(step2.unauthorized_flips, [("INV-AAAAAA", "changed", "no_impact")])

    def test_an_unchanged_disposition_is_applied_and_logged(self) -> None:
        ledger = ProvenanceLedger()
        result = apply_repair_patch_guarded(
            self.draft(),
            {
                "upsert_history": [
                    {"subject": "INV-AAAAAA", "disposition": "changed", "reason": "reworded"}
                ]
            },
            ledger,
            PatchCall(
                call_id="call-1", phase="phase4_repair", prompt_sha256="abc", reasoning="repair"
            ),
        )
        self.assertTrue(result.applied)
        self.assertEqual(ledger.items[0].item_kind, "history")

    def test_unsupported_admission_criteria_are_sanitized_for_entries_and_records(self) -> None:
        ledger = ProvenanceLedger()
        draft = HandoffDraft(
            entries=[
                {
                    "id": "new-clause-1",
                    "kind": "clause",
                    "target": [{"path": "src/a.py"}],
                    "admission": {"criteria": ["spans_locations", "guarded_by_test"]},
                }
            ],
            records=[
                {
                    "key": "inv-new",
                    "kind": "invariant",
                    "id": "INV-BBBBBB",
                    "fields": {"admission": {"criteria": ["spans_locations", "guarded_by_test"]}},
                }
            ],
        )
        fixed = sanitize_new_record_admission_criteria(
            draft, base_invariant_ids={"INV-EXIST1"}, provenance=ledger
        )
        self.assertEqual(fixed, 2)
        self.assertEqual(draft.entries[0]["admission"]["criteria"], ["prevents_costly_mistake"])
        self.assertEqual(
            draft.records[0]["fields"]["admission"]["criteria"], ["prevents_costly_mistake"]
        )
        self.assertEqual(len(ledger.deterministic_alignments), 2)

    def test_a_row_without_a_recorded_origin_fails_the_strict_handoff(self) -> None:
        draft = HandoffDraft(history=[{"subject": "INV-AAAAAA", "disposition": "changed"}])
        with self.assertRaises(HarnessAbort) as raised:
            sanitize_and_validate_strict_handoff(draft, ProvenanceLedger(), set())
        self.assertEqual(raised.exception.stop_reason, StopReason.SCHEMA_OR_REGISTRY_DRIFT)
        self.assertIn("history:INV-AAAAAA", raised.exception.detail)

    def test_a_deterministic_row_is_accepted_and_attached_covers_use_handoff_key(self) -> None:
        ledger = ProvenanceLedger()
        ledger.record(ProvenanceItem("history", "INV-AAAAAA", "", "deterministic_route_sync"))
        ledger.record(ProvenanceItem("entry", "e1", "", "deterministic_route_sync"))
        draft = HandoffDraft(
            entries=[{"id": "e1", "kind": "clause", "invariant_id": "INV-AAAAAA"}],
            history=[
                {
                    "subject": "INV-AAAAAA",
                    "disposition": "moved",
                    "because": "deterministic",
                    "source_call_id": "leak",
                }
            ],
        )
        events = sync_attached_invariant_covers(draft, ledger)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["added_cover"], {"handoff": "e1"})
        handoff = sanitize_and_validate_strict_handoff(draft, ledger, set())
        self.assertEqual(handoff["history"][0]["covers"], [{"handoff": "e1"}])
        self.assertEqual(handoff["history"][0]["because"], ["deterministic"])
        self.assertNotIn("source_call_id", handoff["history"][0])


class CardEditorTests(unittest.TestCase):
    def test_overview_relocation_fences_and_table_wrapping(self) -> None:
        with self.subTest("multi-marker line moved once without duplication"):
            markdown = "# Overview\n\nIntro cites [1] and [2] here.\n\n## Details\n\nBody text.\n"
            self.assertTrue(check_overview_citations_at_end(markdown))
            relocated, moved = relocate_overview_r80_7_citations(markdown)
            self.assertEqual(moved, 1)
            self.assertEqual(relocated.count("Intro cites [1] and [2] here."), 1)
            self.assertFalse(check_overview_citations_at_end(relocated))
        with self.subTest("fenced headings ignored and clean overview untouched"):
            fenced = "# Real\n\n```python\n# not a heading\n## also not\n```\n\n## Real Section\n"
            self.assertEqual(extract_headings(fenced), ["# Real", "## Real Section"])
            clean = "# Overview\n\n## Details\n\nBody text.\n\nClosing cite [2].\n"
            self.assertEqual(relocate_overview_r80_7_citations(clean), (clean, 0))
        with self.subTest("new headerless 3-column rows gain a header"):
            updated = "Intro line.\n| finding one [1] | `sym` | src/a.py |\n| finding two [2] | `sym` | src/b.py |\n"
            wrapped, count = wrap_newly_headerless_3col_citation_rows("Intro line.\n", updated)
            self.assertEqual(count, 1)
            self.assertIn("| Finding | Anchor | Source |", wrapped)
            self.assertIn("| --- | --- | --- |", wrapped)
        with self.subTest("glued citation header separated from paragraph"):
            glued = "Intro paragraph.\n| Finding | Anchor | Source |\n| --- | --- | --- |\n| row [1] | `sym` | src/a.py |\n"
            self.assertIn(
                "Intro paragraph.\n\n| Finding | Anchor | Source |",
                separate_glued_citation_headers("Intro paragraph.\n", glued),
            )


class GuidedCurationClosureTests(_ConfigCase):
    def test_phase2_grounding_covers_and_retry_provenance(self) -> None:
        with self.subTest("ungrounded changed downgrades to moved"):
            inputs = InvariantInputs(
                item={"hunks": [{"diffText": "+real = 2\n"}]},
                record={"statement": "The stored rule."},
                base=None,
                entries=[],
                extra_diffs={},
                covers=["RLZ-1"],
            )
            result = Phase2Result()
            parsed = {
                "disposition": "changed",
                "invariant_quote": "a sentence that is not stored",
                "diff_quote": "a line that is not in the diff",
            }
            downgraded = enforce_quote_grounding(
                parsed, "INV-AAAAAA", inputs, SimpleNamespace(file_diffs={}), result
            )
            self.assertEqual(downgraded["disposition"], "moved")
            self.assertEqual(downgraded["history_row"]["covers"], [{"id": "RLZ-1"}])
            self.assertEqual(result.quote_grounding_downgrades[0]["failed_quote_kind"], "both")
        with self.subTest("merge_covers distinguishes stored vs handoff ids"):
            merged = _merge_covers([], ["RLZ-1"], ["entry-new"])
            self.assertEqual(merged, [{"id": "RLZ-1"}, {"handoff": "entry-new"}])
        with self.subTest("phase2b retry stamps winning call_id without mutating first call"):
            backend = _ScriptedBackend(
                [
                    {
                        "disposition": "no_impact",
                        "history_row": {"subject": "INV-1", "disposition": "no_impact"},
                    },
                    {
                        "disposition": "moved",
                        "history_row": {
                            "subject": "INV-1",
                            "disposition": "moved",
                            "reason": "reanchored",
                        },
                    },
                ]
            )
            ledger = ProvenanceLedger()
            client = PipelineModelClient(
                backend=cast(CurationModelBackend, backend),
                token_gate=PromptTokenGate(slice_token_cap=48_000, chunk_token_target=32_000),
                ledger=ledger,
                default_max_tokens=4096,
            )
            p0 = self.stub_p0({"a.py": "+x=2\n"})
            run = PhaseRun(
                cfg=self.config(llm=PipelineLLMSettings(max_tokens=4096)),
                p0=p0,
                bridge=cast(Any, None),
                llm=client,
                draft=HandoffDraft(),
                provenance=ledger,
            )
            inv_inputs = InvariantInputs(
                item={
                    "invariantId": "INV-1",
                    "hunks": [{"path": "a.py", "diffText": "+x=2\n"}],
                    "anchors": [{"entryId": "RLZ-1", "path": "a.py"}],
                },
                record={"id": "INV-1", "statement": "rule"},
                base=None,
                entries=[],
                extra_diffs={},
                covers=["RLZ-1"],
            )
            run_phase2b_single_invariant(run, inv_inputs, Phase2Result())
            self.assertEqual(len(client.calls), 2)
            self.assertNotIn("_call_id", client.calls[0].parsed_json)
            self.assertEqual(ledger.items[-1].source_call_id, client.calls[1].call_id)
            self.assertEqual(backend.requests[0].max_tokens, 4096)

    def test_focused_large_card_view_and_cumulative_chunk_validation(self) -> None:
        with self.subTest("focused large card view omits unrelated evidence"):
            narrative = "# Card\n\n" + ("Narrative sentence. " * 800) + "\n"
            evidence = "## Evidence\n\n" + "\n".join(
                f"| finding {index} | `sym` | src/other{index}.py |" for index in range(40)
            )
            evidence += "\n| focused | `focus_sym` | src/focus.py |\n"
            view = build_focused_large_card_view(
                existing_text=narrative + evidence,
                source_paths={"src/focus.py"},
            )
            self.assertIsNotNone(view)
            assert view is not None
            self.assertIn("src/focus.py", view)
            self.assertIn("unrelated unchanged evidence lines omitted", view)
        with self.subTest("cumulative chunk review validates against full card"):
            card_text = (
                "# Card\n\nAlpha paragraph.\n" + ("filler line\n" * 40) + "Beta paragraph.\n"
            )
            backend = _ScriptedBackend(
                [
                    {
                        "action": "update",
                        "edit_mode": "targeted_hunks",
                        "hunks": [{"find": "Alpha paragraph.", "replace": "Alpha updated."}],
                        "summary": "a",
                        "reason": "a",
                    },
                    {
                        "action": "update",
                        "edit_mode": "targeted_hunks",
                        "hunks": [{"find": "Beta paragraph.", "replace": "Beta updated."}],
                        "summary": "b",
                        "reason": "b",
                    },
                ]
            )
            cfg = self.config(llm=PipelineLLMSettings(chunk_token_target=120))
            client = PipelineModelClient(
                backend=cast(CurationModelBackend, backend),
                token_gate=PromptTokenGate(slice_token_cap=48_000, chunk_token_target=120),
                ledger=ProvenanceLedger(),
            )
            p0 = self.stub_p0()
            run = PhaseRun(
                cfg=cfg,
                p0=p0,
                bridge=cast(Any, None),
                llm=client,
                draft=HandoffDraft(),
                provenance=ProvenanceLedger(),
            )
            work = CardReviewCall(
                card_rel="a.md", existing=card_text, source_diffs={}, anchors=[], sidecar={}
            )
            _call, parsed = _review_card_chunks(run, work, card_text)
            self.assertEqual(len(parsed["hunks"]), 2)
            self.assertNotIn("dropped_chunk_errors", parsed)

    def test_kb_revision_keep_alignment_uses_canonical_check_and_strips_supersedes(self) -> None:
        draft = HandoffDraft(
            entries=[
                {
                    "id": "handoff:clause",
                    "kind": "realizes",
                    "invariant_id": "INV-AAAAAA",
                    "statement": "model overwrote the stored meaning",
                    "supersedes": ["INV-OLD001"],
                    "scope": {"applicability": "overwritten"},
                }
            ],
            history=[{"subject": "INV-AAAAAA", "disposition": "extended"}],
        )
        ledger = ProvenanceLedger()
        problems = ["history[1] INV-AAAAAA kept revision violation"]
        forced: list[dict[str, object]] = []
        aligned = align_kb_revision_kept_rows(
            draft,
            problems,
            ledger,
            stored_base_by_id={"INV-AAAAAA": {"revision": 3, "applicability": "all"}},
            forced_log=forced,
        )
        self.assertEqual(aligned, ["INV-AAAAAA"])
        entry = draft.entries[0]
        self.assertNotIn("statement", entry)
        self.assertNotIn("supersedes", entry)
        self.assertNotIn("scope", entry)
        self.assertIn("statement", entry["keep"])
        self.assertIn("applicability", entry["keep"])
        self.assertEqual(forced[0]["kept_kb_revision"], 3)
        self.assertEqual(ledger.deterministic_alignments[0]["invariant_id"], "INV-AAAAAA")


class Phase3DependentTests(_ConfigCase):
    def test_dependents_merge_standalone_deferrals_sanitize_descriptors_and_fail_closed(
        self,
    ) -> None:
        with self.subTest("prompt names fields.confirmed.task"):
            prompt = build_phase3_dependent_prompt(
                Phase3DependentPromptRequest(
                    leaf_id="L2",
                    dependent_id="DEP-1",
                    document_path="docs/a.md",
                    document_edited_in_leaf=True,
                    dependent_meta={},
                )
            )
            self.assertIn("fields.confirmed.task", prompt)
        with self.subTest("collect merges changed, stale, and standalone blocking deferrals"):
            bundle = {
                "obligations": {
                    "worklistItems": [
                        {
                            "kind": "changed_document",
                            "subject": "DEP-1",
                            "facts": {"document": "docs/a.md", "revision": 2},
                        }
                    ],
                    "touchedStaleDependents": [
                        {
                            "recordId": "DEP-2",
                            "document": "docs/b.md",
                            "deferred": True,
                            "deferralIds": ["DEF-1"],
                        },
                        {
                            "recordId": "DEP-1",
                            "inChangedDocumentWorklist": True,
                            "touchedMovedLinks": [{"path": "src/a.py"}],
                        },
                    ],
                    "deferrals": {
                        "blocking": [
                            {"recordId": "DEP-2", "id": "DEF-1"},
                            {
                                "recordId": "DEP-3",
                                "document": "docs/c.md",
                                "deferralIds": ["DEF-9"],
                            },
                        ]
                    },
                }
            }
            targets = collect_dependent_targets(bundle)
            self.assertEqual([t["recordId"] for t in targets], ["DEP-1", "DEP-2", "DEP-3"])
            self.assertTrue(targets[2]["deferred"])
            self.assertEqual(targets[2]["deferralIds"], ["DEF-9"])
        with self.subTest("unresolvable links emit canonical stands_on_patch descriptors"):
            cleaned = sanitize_dependent_record(
                {"fields": {"blob": "drop-me"}},
                "DEP-1",
                "docs/a.md",
                unresolvable_links=[
                    {
                        "kind": "file",
                        "path": "src/gone.py",
                        "state": "missing",
                        "reason": "deleted",
                    },
                    {"kind": "record", "id": "INV-GONE01", "revision": 2},
                ],
            )
            removals = cleaned["fields"]["stands_on_patch"]["remove"]
            self.assertEqual(
                removals,
                [{"kind": "file", "path": "src/gone.py"}, {"kind": "record", "id": "INV-GONE01"}],
            )
        with self.subTest("blocking changed_document refuses skip_deferred_unedited"):
            backend = _ScriptedBackend([{"action": "skip_deferred_unedited", "reasoning": "skip"}])
            client = PipelineModelClient(
                backend=cast(CurationModelBackend, backend),
                token_gate=PromptTokenGate(slice_token_cap=48_000, chunk_token_target=32_000),
                ledger=ProvenanceLedger(),
            )
            p0 = self.stub_p0({"docs/a.md": "+hi\n"})
            run = PhaseRun(
                cfg=self.config(),
                p0=p0,
                bridge=cast(Any, None),
                llm=client,
                draft=HandoffDraft(),
                provenance=ProvenanceLedger(),
            )
            bundle = {
                "obligations": {
                    "worklistItems": [
                        {
                            "kind": "changed_document",
                            "subject": "DEP-1",
                            "facts": {"document": "docs/a.md", "revision": 1},
                        }
                    ]
                }
            }
            with self.assertRaises(HarnessAbort) as raised:
                run_phase3(run, bundle)
            self.assertEqual(raised.exception.stop_reason, StopReason.LLM_SCHEMA_INVALID)


class FamilyRouteSyncTests(_ConfigCase):
    def test_family_route_sync_extends_and_logs_alignment_for_new_and_existing_records(
        self,
    ) -> None:
        families = self.root / "memory" / "knowledge" / "families"
        families.mkdir(parents=True)
        (self.root / "src").mkdir()
        (self.root / "src" / "old.py").write_text("old = 1\n", encoding="utf-8")
        (self.root / "src" / "new.py").write_text("new = 2\n", encoding="utf-8")
        (families / "FAM-AAAAAA.json").write_text(
            json.dumps(
                {
                    "id": "FAM-AAAAAA",
                    "title": "A family",
                    "members": ["INV-AAAAAA"],
                    "routes": ["src/old.py"],
                    "admission": "assessed",
                }
            ),
            encoding="utf-8",
        )
        ledger = ProvenanceLedger()
        ledger.record(
            ProvenanceItem(
                item_kind="entry", item_key="handoff:realizes", source_call_id="c1", phase="p2"
            )
        )
        draft = HandoffDraft(
            entries=[
                {
                    "id": "handoff:realizes",
                    "kind": "realizes",
                    "invariant_id": "INV-AAAAAA",
                    "target": [{"path": "src/new.py"}],
                }
            ],
            records=[
                {
                    "key": "fam-a",
                    "kind": "family",
                    "id": "FAM-AAAAAA",
                    "fields": {"routes": ["src/old.py"]},
                }
            ],
            history=[
                {"subject": "FAM-AAAAAA", "disposition": "no_impact", "examined": ["INV-AAAAAA"]}
            ],
        )
        events = sync_family_member_routes(
            draft, memory_root=self.root / "memory", code_root=self.root, provenance=ledger
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["added_routes"], ["src"])
        self.assertEqual(draft.records[0]["fields"]["routes"], ["src"])
        self.assertEqual(draft.history[0]["disposition"], "rerouted")
        self.assertTrue(
            any(
                ev.get("kind") == "family_member_routes_sync"
                for ev in ledger.deterministic_alignments
            )
        )


class _ScriptedBackend:
    """A deterministic backend returning scripted JSON payloads in order."""

    def __init__(self, payloads: list[dict[str, Any]]) -> None:
        self._payloads = list(payloads)
        self.requests: list[Any] = []

    def complete_json(self, request: Any) -> LLMCallResult:
        self.requests.append(request)
        payload = self._payloads[min(len(self.requests) - 1, len(self._payloads) - 1)]
        return LLMCallResult(
            ok=True, raw_text=json.dumps(payload), parsed_json=payload, json_valid=True
        )

    def verbatim_synth_cap(self, max_tokens: int) -> int:
        del max_tokens
        return 64_000

    def close(self) -> None:
        pass

    def __enter__(self) -> _ScriptedBackend:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class _NoCallBackend(_ScriptedBackend):
    """A deterministic stub backend that proves a run made no model call."""

    def __init__(self) -> None:
        super().__init__([])

    def complete_json(self, request: object) -> LLMCallResult:
        raise AssertionError(f"unexpected model call: {request}")


class _FakeBridge(InProcessARBridge):
    """In-process bridge test double mirroring real bundle output and handoff inspection."""

    def __init__(
        self,
        cfg: PipelineConfig,
        bundle: dict[str, Any],
        task_root: Path,
        coordination_root: Path,
        *,
        require_history_subject: str | None = None,
    ) -> None:
        self.cfg = cfg
        self.stats = _BridgeStats()
        self._bundle = bundle
        self._task_root = task_root
        self._coordination_root = coordination_root
        self._bundle_path = cfg.out_dir / "knowledge-curation-bundle.json"
        self.write_calls = 0
        self.require_history_subject = require_history_subject

    @property
    def contract(self) -> Any:
        return SimpleNamespace(
            leaf_id="LEAF-1",
            task_root=self._task_root,
            coordination_root=self._coordination_root,
            repo_name="agents-remember",
            contract_path=self.cfg.contract_path,
        )

    def citation_fix(self, **params: object) -> dict[str, object]:
        del params
        self.stats.record("citation_fix", 0.001)
        return {"ok": True, "state": "complete", "rewrittenCount": 0}

    def route_index_refresh(self, **params: object) -> dict[str, object]:
        del params
        self.stats.record("route_index_refresh", 0.001)
        return {"ok": True, "state": "complete"}

    def knowledge_read(self, **params: object) -> dict[str, object]:
        del params
        self.stats.record("knowledge_read", 0.001)
        self._bundle_path.parent.mkdir(parents=True, exist_ok=True)
        self._bundle_path.write_text(json.dumps(self._bundle), encoding="utf-8")
        return {"ok": True, "report": self._bundle_path.as_posix()}

    def knowledge_write(self, **params: object) -> dict[str, object]:
        self.stats.record("knowledge_write", 0.001)
        self.write_calls += 1
        handoff_path = Path(str(params["handoff_path"]))
        doc = json.loads(handoff_path.read_text(encoding="utf-8"))
        if self.require_history_subject:
            subjects = {str(r.get("subject") or "") for r in doc.get("history") or ()}
            if self.require_history_subject not in subjects:
                return {
                    "ok": False,
                    "state": "refused",
                    "problems": [
                        {
                            "where": "history",
                            "message": f"missing required history row {self.require_history_subject}",
                        }
                    ],
                }
        return {"ok": True, "entryCount": len(doc.get("entries") or ())}

    def memory_quality_check(self, **params: object) -> dict[str, object]:
        del params
        self.stats.record("memory_quality_check", 0.001)
        return {"ok": True, "acceptanceEligible": True, "blocking": []}

    def curator_coherence(self, request: dict[str, object]) -> dict[str, object]:
        self.stats.record("curator_coherence", 0.001)
        candidates = self._coordination_root / "candidates.json"
        if request.get("action") == "prepare":
            candidates.write_text(json.dumps({"candidates": []}), encoding="utf-8")
            return {
                "ok": True,
                "state": "prepared",
                "preparedBindingDigest": "d" * 64,
                "candidatesPath": candidates.as_posix(),
            }
        if request.get("action") == "publish":
            return {"ok": True, "state": "published"}
        return {"ok": True, "state": "valid", "closeoutReady": True}


class OrchestratorOutputTests(_ConfigCase):
    """One real temporary Git world: the whole pipeline through its public entry point."""

    def setUp(self) -> None:
        super().setUp()
        self.code = self.root / "code"
        self.code.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.email", "curator@example.test")
        self._git("config", "user.name", "curator")
        (self.code / "app.py").write_text("x = 1\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", "base")
        self.base = self._git("rev-parse", "HEAD")
        (self.code / "app.py").write_text("x = 2\n", encoding="utf-8")
        self.coordination = self.root / "coordination"
        self.task_root = self.coordination / "tasks" / "agents-remember" / "TASK"
        self.task_root.mkdir(parents=True)
        (self.task_root / "LEAF-1.json").write_text(json.dumps({"id": "LEAF-1"}), encoding="utf-8")
        (self.root / "memory" / "knowledge").mkdir(parents=True)
        self.contract = self.coordination / "tasks" / "agents-remember" / "TASK" / "leaf.md"
        self.contract.write_text("leaf\n", encoding="utf-8")

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.code), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def _cfg(self, **overrides: object) -> PipelineConfig:
        base: dict[str, Any] = {
            "contract_path": self.contract,
            "code_root": self.code,
            "memory_root": self.root / "memory",
            "out_dir": self.root / "out",
            "config_path": self.root / "settings.json",
            "ar": PipelineARSettings(repo_id="agents-remember"),
            "skip_phase4_5": True,
        }
        base.update(overrides)
        return PipelineConfig(**base)

    def _patch_bridge(self, bridge: _FakeBridge) -> None:
        previous = orchestrator_module.InProcessARBridge
        orchestrator_module.InProcessARBridge = cast(Any, lambda _cfg: bridge)
        self.addCleanup(setattr, orchestrator_module, "InProcessARBridge", previous)

    def test_a_no_work_leaf_writes_caller_outputs_and_bridge_tool_stats(self) -> None:
        cfg = self._cfg()
        bundle = {"state": "complete", "gitMeta": {"baseCommit": self.base}, "linkedItems": []}
        self._patch_bridge(_FakeBridge(cfg, bundle, self.task_root, self.coordination))

        result = orchestrator_module.run_curation_pipeline(
            cfg, backend=cast(CurationModelBackend, _NoCallBackend())
        )

        self.assertFalse(result.ok)
        self.assertEqual((result.state, result.stop_reason), ("stopped", "skipped_phase4_5"))
        self.assertEqual(
            sorted(path.name for path in (self.root / "out").iterdir()),
            [
                "handoff.json",
                "knowledge-curation-bundle.json",
                "llm_calls.jsonl",
                "run_provenance.json",
            ],
        )
        provenance = json.loads(
            (self.root / "out" / "run_provenance.json").read_text(encoding="utf-8")
        )
        self.assertGreater(provenance["toolStats"]["bridge"]["total_calls"], 0)
        self.assertIn("phase0_prep", result.phases)

    def test_an_onboarding_trace_card_reaches_the_stub_backend_and_respects_prefix_setting(
        self,
    ) -> None:
        (self.root / "memory" / "onboarding").mkdir(parents=True)
        (self.root / "memory" / "onboarding" / "app.py.md").write_text("# App\n", encoding="utf-8")
        cfg = self._cfg(llm=PipelineLLMSettings(pin_leaf_prefix=False))
        bundle = {
            "state": "complete",
            "gitMeta": {"baseCommit": self.base},
            "linkedItems": [],
            "obligations": {
                "worklistItems": [
                    {
                        "kind": "onboarding_trace",
                        "subject": "onboarding:app.py",
                        "facts": {"markdown": "onboarding/app.py.md", "sources": ["app.py"]},
                    }
                ]
            },
        }
        self._patch_bridge(_FakeBridge(cfg, bundle, self.task_root, self.coordination))
        backend = _ScriptedBackend(
            [{"action": "no_change", "behavior_changed": False, "summary": "ok", "reason": "ok"}]
        )

        result = orchestrator_module.run_curation_pipeline(
            cfg, backend=cast(CurationModelBackend, backend)
        )

        self.assertEqual(result.stop_reason, "skipped_phase4_5")
        self.assertEqual(len(backend.requests), 1)
        self.assertEqual(backend.requests[0].shared_prefix, "")
        handoff = json.loads((self.root / "out" / "handoff.json").read_text(encoding="utf-8"))
        self.assertEqual(handoff["history"][0]["subject"], "onboarding:app.py")

    def test_a_full_six_phase_run_closes_and_unexpected_errors_still_flush_receipts(self) -> None:
        cfg = self._cfg(skip_phase4_5=False)
        bundle = {"state": "complete", "gitMeta": {"baseCommit": self.base}, "linkedItems": []}
        bridge = _FakeBridge(cfg, bundle, self.task_root, self.coordination)
        self._patch_bridge(bridge)

        result = orchestrator_module.run_curation_pipeline(
            cfg, backend=cast(CurationModelBackend, _NoCallBackend())
        )
        self.assertTrue(result.ok)
        self.assertEqual((result.state, result.stop_reason), ("completed", "completed"))

        with self.subTest("unexpected error removes stale handoff and flushes provenance"):

            def _boom(**_kw: object) -> dict[str, object]:
                raise RuntimeError("synthetic boom")

            bridge.knowledge_read = cast(Any, _boom)
            with self.assertRaisesRegex(RuntimeError, "synthetic boom"):
                orchestrator_module.run_curation_pipeline(
                    cfg, backend=cast(CurationModelBackend, _NoCallBackend())
                )
            prov = json.loads(
                (self.root / "out" / "run_provenance.json").read_text(encoding="utf-8")
            )
            self.assertEqual(prov["state"], "error")
            self.assertIn("synthetic boom", prov["detail"])

    def test_a_writer_refusal_is_actually_mutated_by_repair_patch_before_closing(self) -> None:
        cfg = self._cfg(skip_phase4_5=False)
        bundle = {"state": "complete", "gitMeta": {"baseCommit": self.base}, "linkedItems": []}
        bridge = _FakeBridge(
            cfg, bundle, self.task_root, self.coordination, require_history_subject="hunk:repair-1"
        )
        self._patch_bridge(bridge)
        backend = _ScriptedBackend(
            [
                {
                    "upsert_entries": [],
                    "upsert_records": [],
                    "upsert_history": [
                        {
                            "subject": "hunk:repair-1",
                            "disposition": "no_invariant",
                            "reason": "added by repair patch",
                        }
                    ],
                    "request_fresh_rejudgment_subjects": [],
                }
            ]
        )

        result = orchestrator_module.run_curation_pipeline(
            cfg, backend=cast(CurationModelBackend, backend)
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.counts["repairRounds"], 1)
        self.assertEqual(bridge.write_calls, 2)
        handoff = json.loads((self.root / "out" / "handoff.json").read_text(encoding="utf-8"))
        self.assertEqual(handoff["history"][0]["subject"], "hunk:repair-1")

    def test_phase2a_covered_hunk_is_not_reprocessed_by_phase2e(self) -> None:
        cfg = self._cfg()
        bundle = {
            "state": "complete",
            "gitMeta": {"baseCommit": self.base},
            "linkedItems": [],
            "unexplainedHunks": [
                {
                    "path": "app.py",
                    "coverageState": "covered",
                    "hunkSubject": "app.py@1",
                    "diffText": "@@ -1 +1 @@\n-x = 1\n+x = 2\n",
                }
            ],
        }
        self._patch_bridge(_FakeBridge(cfg, bundle, self.task_root, self.coordination))
        backend = _ScriptedBackend(
            [
                {
                    "judgments": [
                        {
                            "decision": "no_invariant",
                            "row_subject": "app.py@1",
                            "reason": "local change",
                        }
                    ],
                    "entries": [],
                    "records": [],
                }
            ]
        )

        result = orchestrator_module.run_curation_pipeline(
            cfg, backend=cast(CurationModelBackend, backend)
        )

        self.assertEqual(result.stop_reason, "skipped_phase4_5")
        self.assertEqual(len(backend.requests), 1)
        calls = [
            json.loads(line)
            for line in (self.root / "out" / "llm_calls.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        self.assertEqual([call["phase"] for call in calls], ["phase2a_unexplained"])
        handoff = json.loads((self.root / "out" / "handoff.json").read_text(encoding="utf-8"))
        self.assertEqual(
            [(row["subject"], row["disposition"]) for row in handoff["history"]],
            [("app.py@1", "no_invariant")],
        )


class RealBridgeIntegrationTests(_ConfigCase):
    """The real in-process bridge and full pipeline over a real temporary AR worktree."""

    def test_real_bridge_and_pipeline_run_against_a_real_contract(self) -> None:
        fixture = QueueFixture(self.root, atomic_b=True, memory_mode="external")
        contract = fixture.contracts[MASTER_B]
        assert contract.memory_worktree is not None
        cfg = PipelineConfig(
            contract_path=contract.contract_path,
            code_root=contract.code_worktree,
            memory_root=contract.memory_worktree,
            out_dir=self.root / "out",
            config_path=fixture.config_path,
            ar=PipelineARSettings(repo_id=REPO),
            skip_phase4_5=True,
        )
        bridge = InProcessARBridge(cfg)
        self.assertEqual(bridge.contract.kind, "leaf")
        self.assertLessEqual(
            {"knowledge_read", "knowledge_write", "citation_fix", "curator_coherence"},
            set(bridge.list_tool_schemas()),
        )

        cp = str(contract.contract_path)
        read = bridge.knowledge_read(view="curation_bundle", contractPath=cp)
        self.assertTrue(read["ok"])
        self.assertEqual(read["payload"]["state"], "complete")
        self.assertTrue(Path(read["report"]).is_file())
        self.assertTrue(bridge.citation_fix(repo_id=REPO, contract_path=cp, dry_run=True)["ok"])
        self.assertTrue(bridge.memory_quality_check(repo_id=REPO, contract_path=cp)["ok"])
        self.assertIn("state", bridge.curator_coherence({"action": "status", "contract_path": cp}))
        self.assertTrue(
            bridge.route_index_refresh(repo_id=REPO, contract_path=cp, dry_run=True)["ok"]
        )
        refused = bridge.knowledge_write(
            contract_path="/tmp/not-this-contract.json",
            handoff_path="/tmp/missing-handoff.json",
            authorization_ref="admitted-curation",
        )
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["state"], "refused")

        backend = _ScriptedBackend(
            [
                {
                    "action": "create",
                    "behavior_changed": True,
                    "edit_mode": "full_markdown",
                    "updated_markdown": "# File Card\n\n## Purpose\n\nDocuments the file.\n",
                    "summary": "created card",
                    "reason": "created card for uncovered file",
                }
            ]
        )
        run_res = orchestrator_module.run_curation_pipeline(
            cfg, backend=cast(CurationModelBackend, backend)
        )
        self.assertEqual(run_res.stop_reason, "skipped_phase4_5", run_res.detail)
        self.assertTrue((self.root / "out" / "run_provenance.json").is_file())
        self.assertTrue((self.root / "out" / "handoff.json").is_file())


class GateAndSanitizationTests(_ConfigCase):
    """Gate eligibility, keep sanitization, MQC redaction, and hunk classification invariants."""

    def test_gate_eligibility_keep_redaction_and_hunk_splitting(self) -> None:
        with self.subTest("citation_fix defaults to not-ok"):
            self.assertFalse(_normalize_citation_fix({}, dry_run=True)["ok"])
        with self.subTest("quality gate enforces ok, blockingCount, and knowledgeGate"):
            self.assertFalse(_quality_eligible({"ok": False, "blockingCount": 0}))
            self.assertFalse(
                _quality_eligible(
                    {"ok": True, "blockingCount": 2, "qualityChecklistStatus": "ready-for-closeout"}
                )
            )
            fail_gate = {
                "ok": True,
                "blockingCount": 0,
                "qualityChecklistStatus": "ready-for-closeout",
                "knowledgeGate": {"state": "fail", "openItemCount": 1, "violationCount": 0},
            }
            pass_gate = {
                **fail_gate,
                "knowledgeGate": {"state": "pass", "openItemCount": 0, "violationCount": 0},
            }
            self.assertFalse(_quality_eligible(fail_gate))
            self.assertTrue(_quality_eligible(pass_gate))
        with self.subTest("keep never repeats a changed field"):
            cleaned = _sanitize_keep(
                {"keep": ["title", "status"], "fields": {"title": "new"}},
                {"title": "old", "status": "active"},
                frozenset({"title", "status"}),
            )
            self.assertEqual(cleaned["keep"], ["status"])
        with self.subTest("overhead is not charged twice when packing"):
            chunks = PromptTokenGate(slice_token_cap=1000, chunk_token_target=200).partition_items(
                ["one", "two", "three"],
                render_item=lambda item: item,
                base_overhead_tokens=50,
                slice_label="packing",
            )
            self.assertEqual([item for chunk in chunks for item in chunk], ["one", "two", "three"])
        with self.subTest("mqc sanitization strips temp paths, pair digests, and row ids"):
            redacted = sanitize_mqc_value(
                [{"msg": "see /tmp/abc/x.json Pair digest:deadbeef ROW-ABCD12"}]
            )
            self.assertNotIn("/tmp/", redacted[0]["msg"])
            self.assertNotIn("ROW-ABCD12", redacted[0]["msg"])
            self.assertIn("<temp-path>", redacted[0]["msg"])
            self.assertNotIn("deadbeef", redacted[0]["msg"])
            checklist_a = {"checklist": "- Pair digest: `deadbeef1234`\n- Status: blocked"}
            checklist_b = {"checklist": "- Pair digest: `999988887777`\n- Status: blocked"}
            self.assertEqual(sanitize_mqc_value(checklist_a), sanitize_mqc_value(checklist_b))
            self.assertEqual(
                sanitize_mqc_value(checklist_a)["checklist"],
                "- Pair digest: `<digest>`\n- Status: blocked",
            )
        with self.subTest("split_hunks separates realization, proof, and non-anchor hunks"):
            real, proof, other = split_hunks_realization_vs_proof(
                {
                    "anchors": [
                        {"entryKind": "realization", "path": "src/a.py", "baseSpan": [1, 10]},
                        {"entryKind": "proof", "path": "tests/t.py", "baseSpan": [1, 10]},
                    ],
                    "hunks": [
                        {"path": "src/a.py", "baseSpan": [2, 3], "diffText": "+a"},
                        {"path": "tests/t.py", "baseSpan": [2, 3], "diffText": "+assert 1"},
                        {"path": "src/other.py", "baseSpan": [1, 2], "diffText": "+c"},
                    ],
                },
                [],
            )
            self.assertEqual((len(real), len(proof), len(other)), (1, 1, 1))
        with self.subTest("model client enforces slice cap fail-closed"):
            client = PipelineModelClient(
                backend=cast(CurationModelBackend, _NoCallBackend()),
                token_gate=PromptTokenGate(slice_token_cap=5, chunk_token_target=5),
                ledger=ProvenanceLedger(),
            )
            with self.assertRaises(HarnessAbort) as raised:
                client.call_json(
                    ModelCallSpec(
                        phase="p",
                        slice_label="s",
                        system_prompt="sys " * 20,
                        user_prompt="usr " * 20,
                    )
                )
            self.assertEqual(raised.exception.stop_reason, StopReason.SLICE_OVERFLOW)
            self.assertTrue(callable(run_phase0))


if __name__ == "__main__":
    unittest.main()
