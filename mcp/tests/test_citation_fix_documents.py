"""MIK-R110 rule 2: ``citation_fix`` takes several cards in one call and answers a status.

Evidence item 1, each behavior with a test that fails without the change:

- a list of cards in one call leaves the same bytes as one call per card;
- a list of ``MAX_CURATOR_SOURCE_CANDIDATES`` documents is taken and one more is
  refused before anything is read; the bound is that constant and no second number;
- a list of clean cards gives an answer no longer than that of one clean card,
  apart from the count;
- a dry run writes nothing; a card outside the list is untouched;
- both parameters together and an empty list are refused;
- one refused document does not stop the others;
- the same through the command line, which prints the whole result.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import knowledge_conversion_test_support as conversion_fixture
from agents_remember.application import memory_tools
from agents_remember.application.file_briefs.folder import tree_named
from agents_remember.application.memory_tools import (
    CitationOperationScope,
)
from agents_remember.application.tool_answer_log import tool_call_context
from agents_remember.cli import memory_citations
from agents_remember.kernel.memory_ignore import ignore_briefs
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.mcp.registration.memory import register_memory_tools
from agents_remember.mcp.tools.read_files import read_ar_files_payload
from agents_remember.memory.conversion import card_authoring as ca_mod
from agents_remember.memory.conversion.code_objects import CodeObjects
from agents_remember.memory.conversion.convert import convert_memory
from agents_remember.memory.conversion.inputs import memory_from_directory, write_changed
from agents_remember.memory.knowledge_index.tree import directory_key
from agents_remember.memory_quality import reference_state as rs_mod
from agents_remember.memory_quality.style.citations import extents as ext_mod
from agents_remember.models.curation_pipeline.contracts import StructuredCitation
from agents_remember.models.lifecycles.curator_coherence import MAX_CURATOR_SOURCE_CANDIDATES
from knowledge_conversion_test_support import (
    APP,
    APP_SOURCE,
    CodeFixture,
    code_repository,
    memory_repository,
)

MCP_SRC = Path(__file__).resolve().parents[1] / "src"

# Git commit hashes seed the cards' verification stamps, so two fixture trees built by the
# same test differ unless Git's clock is fixed. The fixer never writes a stamp: with a
# fixed clock the trees are identical and the byte comparison below is exact.
FIXED_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+00:00",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+00:00",
}


def _frozen_git() -> mock._patch_dict:
    return mock.patch.dict(os.environ, FIXED_GIT_ENV)


class DocumentListRefusalTests(unittest.TestCase):
    """The list's shape is refused before anything is read, naming the bound and the count."""

    def test_document_and_documents_together_are_refused(self) -> None:
        with self.assertRaises(ValueError) as caught:
            CitationOperationScope(document="kernel/a.py.md", documents=("kernel/a.py.md",))
        self.assertIn("not both", str(caught.exception))

    def test_an_empty_list_is_refused(self) -> None:
        with self.assertRaises(ValueError) as caught:
            CitationOperationScope(documents=())
        self.assertIn("empty", str(caught.exception))

    def test_a_full_list_is_taken_and_one_more_is_refused_with_bound_and_count(self) -> None:
        full = tuple(f"card-{index}.md" for index in range(MAX_CURATOR_SOURCE_CANDIDATES))
        taken = CitationOperationScope(documents=full)
        self.assertIsNotNone(taken.documents)
        assert taken.documents is not None
        self.assertEqual(len(taken.documents), len(full))
        too_many = (*full, "one-more.md")
        with (
            mock.patch.object(Path, "rglob", side_effect=AssertionError("refusal read memory")),
            self.assertRaises(ValueError) as caught,
        ):
            CitationOperationScope(documents=too_many)
        message = str(caught.exception)
        self.assertIn(str(MAX_CURATOR_SOURCE_CANDIDATES), message)
        self.assertIn(str(MAX_CURATOR_SOURCE_CANDIDATES + 1), message)

    def test_the_bound_is_the_constant_with_no_second_number(self) -> None:
        consumers = [
            MCP_SRC / "agents_remember/application/memory_tools.py",
            MCP_SRC / "agents_remember/mcp/registration/memory.py",
            MCP_SRC / "agents_remember/cli/memory_citations.py",
        ]
        for path in consumers:
            self.assertNotIn(
                str(MAX_CURATOR_SOURCE_CANDIDATES),
                path.read_text(encoding="utf-8"),
                f"{path.name} sets a number of its own",
            )

    def test_other_operations_refuse_the_list(self) -> None:
        scope = CitationOperationScope(documents=("kernel/a.py.md",))
        with self.assertRaises(ValueError) as caught:
            scope.validate()
        self.assertIn("only citation_fix", str(caught.exception))

    # MIK-R46 rule 1 removed test_a_list_without_a_snapshot_is_refused_before_tree_reads:
    # the snapshot rule ("--document and --expected-snapshot together") belonged to the
    # old-format path, which now refuses with the one legacy-format message before any
    # snapshot check; on converted memory a document list needs no snapshot (MIK-R110
    # rule 2, _converted_citation_fix handles each card alone).


def _convert(memory: Path, code: CodeFixture) -> None:
    outcome = convert_memory(
        memory_from_directory(memory), CodeObjects(code.root), paired_commit=code.head
    )
    write_changed(memory, outcome.changed)


class ConvertedListFixTests(unittest.TestCase):
    """One call with several cards on converted memory."""

    def _stale_converted_tree(self, root: Path, *, source: str = APP) -> tuple[CodeFixture, Path]:
        code = code_repository(root / "code")
        memory = root / "memory"
        memory_repository(memory, code)
        _convert(memory, code)
        # A mechanical move elsewhere: the app card's and the route card's anchors re-record.
        (code.root / source).write_text("# moved\n" + APP_SOURCE, encoding="utf-8")
        return code, memory

    def _tree_bytes(self, memory: Path) -> dict[str, bytes]:
        onboarding = memory / "onboarding"
        return {
            path.relative_to(onboarding).as_posix(): path.read_bytes()
            for path in sorted((*onboarding.rglob("*.md"), *onboarding.rglob("*.json")))
            if path.is_file() and not path.name.endswith(".index.json")
        }

    def _fix(
        self,
        memory: Path,
        code: CodeFixture,
        scope: CitationOperationScope,
        *,
        refresh_briefs: bool = True,
    ) -> dict[str, Any]:
        leaf = SimpleNamespace(
            repo_id="demo", onboarding_root=memory / "onboarding", code_root=code.root
        )
        with mock.patch.object(memory_tools, "_leaf_memory_writer_scope", return_value=leaf):
            # The coordination root holds the read index the briefs are written from after the
            # fix.
            return memory_tools.citation_fix_tool(
                cast(Any, SimpleNamespace(coordination_root=memory.parent / "coordination")),
                repo_id="demo",
                contract_path="contract.md",
                operation_scope=scope,
                refresh_briefs=refresh_briefs,
            )

    def _assert_brief_read_is_current(self, memory: Path, code: CodeFixture, source: str) -> None:
        coordination = memory.parent / "coordination"
        official_memory = coordination / "memory-repos" / "ar-demo"
        official_memory.parent.mkdir(parents=True)
        (coordination / "tasks").mkdir()
        (coordination / "system").mkdir()
        memory.rename(official_memory)
        config = McpRuntimeConfig(
            config_path=coordination / "settings.json",
            coordination_root=coordination,
            workspace_root=memory.parent,
            transcript_root=coordination / "logs",
            repositories={
                "demo": RepositoryScope(repo_id="demo", path=code.root, memory_root=official_memory)
            },
        )
        before = {path: path.read_bytes() for path in official_memory.rglob("*") if path.is_file()}
        with tool_call_context(
            "read_ar_files", {"repo_id": "demo", "files": [source]}, config=config
        ):
            result = read_ar_files_payload(config, "demo", [source])
        self.assertEqual(result["files"][0]["path"], source)
        brief = result["files"][0]["brief"]
        self.assertTrue(brief["current"], brief)
        self.assertNotIn("freshness", brief)
        after = {path: path.read_bytes() for path in official_memory.rglob("*") if path.is_file()}
        self.assertEqual(before, after)

    def test_a_list_leaves_the_same_record_as_one_call_per_card(self) -> None:
        app_doc, route_doc = f"{APP}.md", "src/overview.md"
        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            code, memory = self._stale_converted_tree(Path(raw))
            listed = self._fix(memory, code, CitationOperationScope(documents=(app_doc, route_doc)))
            listed_bytes = self._tree_bytes(memory)
        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            code, memory = self._stale_converted_tree(Path(raw))
            for name in (app_doc, route_doc):
                single = self._fix(memory, code, CitationOperationScope(document=name))
                self.assertTrue(single["ok"], single)
            self.assertEqual(self._tree_bytes(memory), listed_bytes)
        self.assertTrue(listed["ok"], listed)
        self.assertEqual(listed["documentCount"], 2)

    def test_a_fix_writes_the_brief_of_its_card_again(self) -> None:
        old_tree = "0" * 40
        for source in (APP, "src/pkg/overview.py"):
            with (
                self.subTest(source=source),
                _frozen_git(),
                tempfile.TemporaryDirectory() as raw,
                mock.patch.multiple(
                    conversion_fixture,
                    APP=source,
                    APP_CARD=f"onboarding/{source}.md",
                    APP_SIDECAR=f"onboarding/{source}.json",
                    STRAY_ROW=conversion_fixture.STRAY_ROW.replace(APP, source),
                ),
            ):
                code, memory = self._stale_converted_tree(Path(raw), source=source)
                ignore_briefs(memory)
                brief = memory / "briefs" / f"{source}.md"
                brief.parent.mkdir(parents=True)
                brief.write_text(f"<!-- memory tree {old_tree} -->\nold\n", encoding="utf-8")
                result = self._fix(memory, code, CitationOperationScope(document=f"{source}.md"))
                self.assertTrue(result["ok"], result)
                self.assertNotIn("briefsProblem", result)
                self.assertEqual(result["rewrittenSidecars"], [f"onboarding/{source}.json"])
                self.assertEqual(tree_named(brief), directory_key(memory))
                self.assertIn(f"# Brief: `{source}`", brief.read_text(encoding="utf-8"))
                self._assert_brief_read_is_current(memory, code, source)

    def test_a_leaf_fix_refreshes_after_authoring_without_a_mechanical_rewrite(self) -> None:
        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            code = code_repository(root / "code")
            memory = root / "memory"
            memory_repository(memory, code)
            _convert(memory, code)
            ignore_briefs(memory)
            card_path = f"onboarding/{APP}.md"
            card = memory / card_path
            card.write_text(
                card.read_text(encoding="utf-8")
                + "\n| Finding | Anchor | Source |\n| --- | --- | --- |\n"
                + f"| Alpha is linked. | `alpha` | {APP}:4-5 |\n",
                encoding="utf-8",
            )
            result = self._fix(memory, code, CitationOperationScope(document=f"{APP}.md"))
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["authoring"]["authoredCards"], [card_path])
            self.assertEqual(result["rewrittenSidecars"], [])
            self.assertTrue((memory / "briefs" / f"{APP}.md").is_file())
            self.assertIn(card_path, result["writeManifest"]["written"])
            self.assertIn(f"briefs/{APP}.md", result["writeManifest"]["written"])

        with (
            self.subTest("refresh_briefs_false_skips_briefs"),
            _frozen_git(),
            tempfile.TemporaryDirectory() as raw,
        ):
            root = Path(raw)
            code = code_repository(root / "code")
            memory = root / "memory"
            memory_repository(memory, code)
            _convert(memory, code)
            ignore_briefs(memory)
            card_path = f"onboarding/{APP}.md"
            card = memory / card_path
            card.write_text(
                card.read_text(encoding="utf-8")
                + "\n| Finding | Anchor | Source |\n| --- | --- | --- |\n"
                + f"| Alpha is linked. | `alpha` | {APP}:4-5 |\n",
                encoding="utf-8",
            )
            result = self._fix(
                memory,
                code,
                CitationOperationScope(document=f"{APP}.md"),
                refresh_briefs=False,
            )
            self.assertTrue(result["ok"], result)
            self.assertFalse((memory / "briefs").exists())
            self.assertIn(card_path, result["writeManifest"]["written"])
            self.assertFalse(
                any(path.startswith("briefs/") for path in result["writeManifest"]["written"])
            )
        self._assert_partial_brief_write_failure()

    def _assert_partial_brief_write_failure(self) -> None:
        with (
            self.subTest("partial_brief_write_failure_reports_written_briefs_and_problem"),
            _frozen_git(),
            tempfile.TemporaryDirectory() as raw,
        ):
            root = Path(raw)
            code = code_repository(root / "code")
            memory = root / "memory"
            memory_repository(memory, code)
            _convert(memory, code)
            ignore_briefs(memory)
            card_path = f"onboarding/{APP}.md"
            card = memory / card_path
            card.write_text(
                card.read_text(encoding="utf-8")
                + "\n| Finding | Anchor | Source |\n| --- | --- | --- |\n"
                + f"| Alpha is linked. | `alpha` | {APP}:4-5 |\n",
                encoding="utf-8",
            )
            real_replace = os.replace
            brief_calls = 0

            def fail_second_brief(src: Any, dst: Any) -> None:
                nonlocal brief_calls
                if "briefs" in Path(dst).parts:
                    brief_calls += 1
                    if brief_calls == 2:
                        raise OSError("disk full")
                real_replace(src, dst)

            with mock.patch("os.replace", side_effect=fail_second_brief):
                result = self._fix(memory, code, CitationOperationScope(document=f"{APP}.md"))
            self.assertTrue(result["ok"], result)
            self.assertIn("disk full", result.get("briefsProblem", ""))
            disk_briefs = {
                p.relative_to(memory).as_posix()
                for p in (memory / "briefs").rglob("*")
                if p.is_file() and p.name != ".lock"
            }
            self.assertTrue(disk_briefs)
            self.assertFalse(any(p.endswith(".tmp") for p in disk_briefs))
            manifest_briefs = {
                p for p in result["writeManifest"]["written"] if p.startswith("briefs/")
            }
            self.assertEqual(manifest_briefs, disk_briefs)

    def test_a_leaf_fix_without_the_ignore_line_defers_briefs(self) -> None:
        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            code, memory = self._stale_converted_tree(Path(raw))
            ignore = memory / ".gitignore"
            previous = ignore.read_bytes() if ignore.exists() else None
            result = self._fix(memory, code, CitationOperationScope(document=f"{APP}.md"))
            self.assertTrue(result["ok"], result)
            self.assertTrue(result["rewrittenSidecars"])
            self.assertIn("effective /briefs/ rule", result["briefsProblem"])
            self.assertEqual(ignore.read_bytes() if ignore.exists() else None, previous)
            self.assertFalse((memory / "briefs").exists())

    def test_one_refused_card_does_not_stop_the_others(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            code, memory = self._stale_converted_tree(Path(raw))
            result = self._fix(
                memory,
                code,
                CitationOperationScope(documents=("no-such-card.py.md", f"{APP}.md")),
            )
        self.assertFalse(result["ok"])
        refused_cards = [one["card"] for one in result["authoring"]["refused"]]
        self.assertEqual(len(refused_cards), 1)
        self.assertIn("no-such-card.py.md", refused_cards[0])
        self.assertEqual(result["refusedCount"], 1)

    def test_a_returned_refusal_is_not_rewritten(self) -> None:
        # MIK-R45/INV-13QTT2 refused-byte preservation through the multi-card
        # loop: authoring records the refusal without raising (no ValueError),
        # and the mechanical re-record must skip that sidecar exactly as the
        # singleton call does -- singleton-equivalence (MIK-R110 rule 2).
        app_doc, route_doc = f"{APP}.md", "src/overview.md"
        with tempfile.TemporaryDirectory() as raw:
            code, memory = self._stale_converted_tree(Path(raw))
            broken = memory / "onboarding" / f"{APP}.json"
            broken.parent.mkdir(parents=True, exist_ok=True)
            broken.write_text("{ not json", encoding="utf-8")
            result = self._fix(memory, code, CitationOperationScope(documents=(app_doc, route_doc)))
            self.assertFalse(result["ok"])
            refused_cards = [one["card"] for one in result["authoring"]["refused"]]
            self.assertIn(f"onboarding/{app_doc}", refused_cards)
            self.assertEqual(broken.read_bytes(), b"{ not json")
            self.assertEqual(result["refusedCount"], 1)
        self._assert_new_file_sidecar_source_guards()

    def _assert_new_file_sidecar_source_guards(self) -> None:
        citation = StructuredCitation(finding="Alpha.", anchor="`alpha`", source=f"{APP}:4-5")
        table = f"# Card\n\n## Evidence\n\n| Finding | Anchor | Source |\n| --- | --- | --- |\n| Alpha. | `alpha` | {APP}:4-5 |\n"

        for kind, source in (("missing", "src/pkg/phantom.py"), ("symlink", "src/pkg/link.py")):
            with (
                self.subTest(new_file_card_refused=kind),
                _frozen_git(),
                tempfile.TemporaryDirectory() as raw,
            ):
                code, memory = self._stale_converted_tree(Path(raw))
                if kind == "symlink":
                    (code.root / source).symlink_to("app.py")
                card_rel, sidecar_rel = f"onboarding/{source}.md", f"onboarding/{source}.json"
                (memory / card_rel).write_text(table, encoding="utf-8")
                before_md = (memory / card_rel).read_bytes()

                report = ca_mod.author_card_references(memory, code.root, only=f"{source}.md")
                self.assertEqual([r["card"] for r in report["refused"]], [card_rel])
                self.assertIn(source, report["refused"][0]["reason"])
                self.assertEqual((memory / card_rel).read_bytes(), before_md)
                self.assertFalse((memory / sidecar_rel).exists())

                with self.assertRaises(ca_mod.CardAuthoringError) as caught:
                    ca_mod.author_structured_references(memory, code.root, card_rel, [citation])
                self.assertIn(card_rel, str(caught.exception))
                self.assertIn(source, str(caught.exception))
                self.assertEqual((memory / card_rel).read_bytes(), before_md)
                self.assertFalse((memory / sidecar_rel).exists())

        with (
            self.subTest("new_overview_card_allowed_both_routes"),
            _frozen_git(),
            tempfile.TemporaryDirectory() as raw,
        ):
            root = Path(raw)
            c1, m1 = self._stale_converted_tree(root / "table")
            c2, m2 = self._stale_converted_tree(root / "struct")
            ov_rel, ov_sc = "onboarding/src/pkg/overview.md", "onboarding/src/pkg/overview.json"
            (m1 / ov_rel).write_text(table, encoding="utf-8")
            (m2 / ov_rel).write_text("# Package\n\n## Evidence\n", encoding="utf-8")
            r1 = ca_mod.author_card_references(m1, c1.root, only="src/pkg/overview.md")
            self.assertEqual(r1["refused"], [])
            self.assertTrue((m1 / ov_sc).is_file())
            m_struct = ca_mod.author_structured_references(m2, c2.root, ov_rel, [citation])
            self.assertIn(ov_sc, m_struct.written)
            self.assertTrue((m2 / ov_sc).is_file())

        with (
            self.subTest("existing_card_deleted_source_allowed_both_routes"),
            _frozen_git(),
            tempfile.TemporaryDirectory() as raw,
        ):
            root = Path(raw)
            c1, m1 = self._stale_converted_tree(root / "table")
            c2, m2 = self._stale_converted_tree(root / "struct")
            (c1.root / APP).unlink()
            (c2.root / APP).unlink()
            card_rel = f"onboarding/{APP}.md"
            (m1 / card_rel).write_text(
                (m1 / card_rel).read_text(encoding="utf-8")
                + "\n| Finding | Anchor | Source |\n| --- | --- | --- |\n| Test exists. | `test_alpha` | tests/test_app.py:1-2 |\n",
                encoding="utf-8",
            )
            r1 = ca_mod.author_card_references(m1, c1.root, only=f"{APP}.md")
            self.assertEqual(r1["refused"], [])
            self.assertEqual(r1["authoredCards"], [card_rel])
            m_struct = ca_mod.author_structured_references(
                m2,
                c2.root,
                card_rel,
                [
                    StructuredCitation(
                        finding="Test exists.",
                        anchor="`test_alpha`",
                        source="tests/test_app.py:1-2",
                    )
                ],
            )
            self.assertIn(card_rel, m_struct.written)

    def test_returned_refusals_are_excluded_from_the_refresh(self) -> None:
        # The exact composition the multi-card loop must keep: authoring
        # records a refusal by returning it (no ValueError raised), and the
        # mechanical re-record for that card must exclude its sidecar --
        # singleton-equivalence (MIK-R110 rule 2) with MIK-R45/INV-13QTT2
        # refused-byte preservation.
        seen: dict[str, Any] = {}

        def fake_fix(_memory_root: Any, _code_root: Any, **kwargs: Any) -> dict[str, Any]:
            seen.update(kwargs)
            return {
                "ok": True,
                "status": "converted",
                "dryRun": False,
                "refreshedAnchors": 0,
                "rewrittenSidecars": [],
                "unreadableSidecars": [],
                "stale": [],
            }

        authoring = {
            "dryRun": False,
            "authoredReferences": 0,
            "reauthoredReferences": 0,
            "removedReferences": 0,
            "authoredCards": [],
            "createdSidecars": [],
            "unresolvedTargets": [],
            "refused": [{"card": "onboarding/x.md", "reason": "stale anchor"}],
        }
        with (
            mock.patch.object(
                memory_tools.card_authoring,
                "author_card_references",
                return_value=authoring,
            ),
            mock.patch.object(memory_tools.reference_state, "fix_references", side_effect=fake_fix),
        ):
            memory_tools._converted_citation_fix(
                Path("/memory"),
                Path("/code"),
                CitationOperationScope(documents=("x.md",)),
                False,
            )
        self.assertEqual(seen.get("only"), "onboarding/x.json")
        self.assertEqual(seen.get("exclude"), {"onboarding/x.json"})

    def test_batched_documents_share_code_capture_and_working_files_and_clean_up_scopes(
        self,
    ) -> None:
        app_doc, route_doc = f"{APP}.md", "src/overview.md"
        with tempfile.TemporaryDirectory() as raw:
            code, memory = self._stale_converted_tree(Path(raw))
            table = (
                "\n| Finding | Anchor | Source |\n"
                "| --- | --- | --- |\n"
                f"| Helper check. | `alpha` | {APP}:5-6 |\n"
            )
            (memory / "onboarding" / app_doc).write_text(
                (memory / "onboarding" / app_doc).read_text(encoding="utf-8") + table,
                encoding="utf-8",
            )
            (memory / "onboarding" / route_doc).write_text(
                (memory / "onboarding" / route_doc).read_text(encoding="utf-8") + table,
                encoding="utf-8",
            )
            with (
                mock.patch.object(
                    ca_mod, "worktree_candidate_tree", wraps=ca_mod.worktree_candidate_tree
                ) as capture_spy,
                mock.patch.object(ext_mod, "_definitions", wraps=ext_mod._definitions) as defs_spy,
                mock.patch.object(Path, "rglob", wraps=Path.rglob) as rglob_spy,
            ):
                result = self._fix(
                    memory, code, CitationOperationScope(documents=(app_doc, route_doc))
                )
            self.assertTrue(result["ok"], result)
            self.assertEqual(len(result["authoring"]["authoredCards"]), 2)
            self.assertEqual(result["authoring"]["unresolvedTargets"], [])
            self.assertEqual(capture_spy.call_count, 1)
            self.assertEqual(defs_spy.call_count, 1)
            self.assertEqual(rglob_spy.call_count, 0)
            self.assertIsNone(ca_mod._authoring_code_in_call.get())
            self.assertIsNone(rs_mod._working_files_in_call.get())
            self.assertIsNone(ext_mod._definitions_in_call.get())

        with self.subTest(
            "batch_manifest_accumulates_without_quadratic_merges_and_no_legacy_synth"
        ):
            from agents_remember.application import citation_fix_converted as cfc_mod  # noqa: PLC0415
            from agents_remember.models.curation_pipeline.contracts import (  # noqa: PLC0415
                WriteManifest,
            )

            # No legacy authoredCards/createdSidecars fallback when authoring has no writeManifest.
            no_legacy = memory_tools._citation_fix_write_manifest(
                {
                    "authoring": {
                        "authoredCards": ["onboarding/x.md"],
                        "createdSidecars": ["onboarding/x.json"],
                    },
                    "rewrittenSidecars": [],
                },
                dry_run=False,
            )
            self.assertEqual(no_legacy, WriteManifest())

            # Scaling: 5 vs 20 distinct documents plus repeated targets materialize WriteManifest once.
            for distinct in (5, 20):
                docs = (*(f"pkg/file_{i}.py.md" for i in range(distinct)), "pkg/file_0.py.md")

                def fake_author(
                    _m: Any, _c: Any, *, only: str | None = None, dry_run: bool = False
                ) -> dict[str, Any]:
                    assert only is not None
                    card = f"onboarding/{only}"
                    sidecar = card[:-3] + ".json"
                    return {
                        "dryRun": dry_run,
                        "authoredReferences": 1,
                        "reauthoredReferences": 0,
                        "removedReferences": 0,
                        "authoredCards": [card],
                        "createdSidecars": [],
                        "unresolvedTargets": [],
                        "refused": [],
                        "writeManifest": {
                            "written": [card, sidecar],
                            "removed": [],
                            "external_written": [],
                        },
                    }

                def fake_fix(_m: Any, _c: Any, **_kw: Any) -> dict[str, Any]:
                    return {
                        "ok": True,
                        "status": "converted",
                        "dryRun": False,
                        "refreshedAnchors": 0,
                        "rewrittenSidecars": [],
                        "unreadableSidecars": [],
                        "stale": [],
                    }

                with (
                    mock.patch.object(
                        cfc_mod.card_authoring, "author_card_references", side_effect=fake_author
                    ),
                    mock.patch.object(
                        cfc_mod.reference_state, "fix_references", side_effect=fake_fix
                    ),
                    mock.patch.object(cfc_mod.card_authoring, "authoring_code_scope"),
                    mock.patch.object(cfc_mod.reference_state, "working_files_scope"),
                    mock.patch.object(cfc_mod.extents, "definition_scope"),
                    mock.patch.object(cfc_mod.grammars, "repository_language_set_scope"),
                    mock.patch.object(cfc_mod.grammars, "language_set_scope"),
                    mock.patch.object(
                        WriteManifest, "merge", wraps=WriteManifest.merge
                    ) as merge_spy,
                    mock.patch.object(
                        WriteManifest, "model_validate", wraps=WriteManifest.model_validate
                    ) as val_spy,
                ):
                    out = cfc_mod.converted_citation_fix(
                        Path("/memory"), Path("/code"), documents=docs, dry_run=False
                    )
                self.assertEqual(merge_spy.call_count, 0)
                self.assertEqual(val_spy.call_count, 0)
                expected_written = []
                for idx in range(distinct):
                    expected_written.extend(
                        [f"onboarding/pkg/file_{idx}.py.md", f"onboarding/pkg/file_{idx}.py.json"]
                    )
                self.assertEqual(out["authoring"]["writeManifest"]["written"], expected_written)


class CitationFixCommandTests(unittest.TestCase):
    """The command line takes ``--document`` several times with the same meaning."""

    def test_document_is_repeatable(self) -> None:
        parser = argparse.ArgumentParser()
        memory_citations.add_arguments(parser)
        parsed = parser.parse_args(
            ["--repo", "demo", "--contract", "contract.md", "--fix", "--document", "a.md"]
        )
        self.assertEqual(parsed.document, ["a.md"])
        repeated = parser.parse_args(
            [
                "--repo",
                "demo",
                "--contract",
                "contract.md",
                "--fix",
                "--document",
                "a.md",
                "--document",
                "b.md",
            ]
        )
        self.assertEqual(repeated.document, ["a.md", "b.md"])

    def test_several_documents_without_fix_are_refused(self) -> None:
        namespace = argparse.Namespace(
            repo="demo",
            contract="contract.md",
            config=None,
            fix=False,
            document=["a.md", "b.md"],
            dry_run=False,
        )
        self.assertEqual(memory_citations.run(namespace), 1)

    def test_several_documents_print_the_whole_result(self) -> None:
        namespace = argparse.Namespace(
            repo="demo",
            contract="contract.md",
            config="fixture-settings.json",
            fix=True,
            document=["a.md", "b.md"],
            dry_run=True,
        )
        payload = {
            "ok": True,
            "operation": "citation_fix",
            "repoId": "demo",
            "dryRun": True,
            "documentCount": 2,
            "rewrittenCount": 0,
            "staleCount": 0,
            "unreadableCount": 0,
            "refusedCount": 0,
        }
        seen: dict[str, Any] = {}
        real_scope = CitationOperationScope

        def capture(**kwargs: Any) -> CitationOperationScope:
            seen.update(kwargs)
            return real_scope(**kwargs)

        with (
            mock.patch.object(memory_citations, "load_config", return_value=object()),
            mock.patch.object(
                memory_citations, "citation_fix_tool", return_value=dict(payload)
            ) as fix,
            mock.patch.object(memory_citations, "CitationOperationScope", side_effect=capture),
            io.StringIO() as printed,
            redirect_stdout(printed),
        ):
            self.assertEqual(memory_citations.run(namespace), 0)
            self.assertEqual(json.loads(printed.getvalue()), payload)
        self.assertEqual(seen["documents"], ("a.md", "b.md"))
        self.assertIsNone(seen["document"])
        self.assertEqual(fix.call_count, 1)


class CitationFixRegistrationTests(unittest.TestCase):
    """The registered tool declares ``documents``."""

    def test_the_registered_tool_declares_documents(self) -> None:
        server = register_memory_tools.__globals__["MCPServer"]("test")
        config = SimpleNamespace(repositories={})
        register_memory_tools(server, config)  # type: ignore[arg-type]
        tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
        self.assertIn("citation_fix", tools)
        schema = dict(tools["citation_fix"].input_schema)
        self.assertIn("documents", schema["properties"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
