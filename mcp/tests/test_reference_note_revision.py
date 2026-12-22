"""MIK-R198 rule 6a: a reference's note is revised in place, and nothing else moves.

Evidence item 8a, each behavior with the test that proves it:

- **the fails-before case.** On a converted scratch pair whose source moved, a table row naming ``[n]``
  re-resolves that reference's targets: the recorded anchor changes. The note-only revision changes the
  note and leaves every target, anchor and other reference byte-identical, and mints no reference number.
- a missing key, a stale input (a base digest that is not the sidecar's current bytes), an empty note, an
  absent card and an absent sidecar are refused, and the sidecar is left exactly as it was;
- the leaf the contract encloses is recorded as the author, and a dry run writes nothing;
- **mechanical non-rewrite:** the shipped fixer re-points a moved anchor and leaves its note unchanged.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

MCP_SRC = Path(__file__).resolve().parents[1] / "src"
MCP_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(MCP_SRC))
sys.path.insert(0, str(MCP_TESTS))

from agents_remember.application import memory_tools
from agents_remember.application.file_briefs.folder import tree_named
from agents_remember.application.memory_tools import CitationOperationScope
from agents_remember.kernel import atomic_write as aw_mod
from agents_remember.kernel.memory_ignore import briefs_ignored, ignore_briefs
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.mcp.tools import memory as mcp_memory_tools
from agents_remember.memory.conversion import card_authoring
from agents_remember.memory.conversion.code_objects import CodeObjects
from agents_remember.memory.conversion.convert import convert_memory
from agents_remember.memory.conversion.inputs import memory_from_directory, write_changed
from agents_remember.memory.knowledge_index.tree import directory_key
from agents_remember.memory_quality.knowledge_validator import markers as mk_mod
from agents_remember.models.curation_pipeline.contracts import StructuredCitation, WriteManifest
from agents_remember.models.knowledge_files.canonical import canonical_text, parse_json
from knowledge_conversion_test_support import (
    APP,
    APP_CARD,
    APP_SIDECAR,
    APP_SOURCE,
    CodeFixture,
    code_repository,
    memory_repository,
)
from tool_answer_l110_rows import assert_production_answer

FIXED_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+00:00",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+00:00",
}

LEAF = "260928-MIK-L191"


def _frozen_git() -> mock._patch_dict:
    return mock.patch.dict(os.environ, FIXED_GIT_ENV)


def _converted(root: Path) -> tuple[CodeFixture, Path]:
    code = code_repository(root / "code")
    memory = root / "memory"
    memory_repository(memory, code)
    outcome = convert_memory(
        memory_from_directory(memory), CodeObjects(code.root), paired_commit=code.head
    )
    write_changed(memory, outcome.changed)
    return code, memory


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _references(memory: Path) -> dict[str, Any]:
    return parse_json((memory / APP_SIDECAR).read_text(encoding="utf-8"))["references"]


def _without_note(document: dict[str, Any], key: str) -> str:
    stripped = json.loads(json.dumps(document))
    stripped["references"][key].pop("note", None)
    return canonical_text(stripped)


def _leaf_scope(memory: Path, code: CodeFixture) -> SimpleNamespace:
    return SimpleNamespace(
        repo_id="demo",
        onboarding_root=memory / "onboarding",
        code_root=code.root,
        contract=SimpleNamespace(leaf_id=LEAF, worktree_name="l191"),
    )


def _revise(  # noqa: PLR0913 -- the tests state the revision's named inputs
    memory: Path,
    *,
    card: str,
    number: int,
    note: str,
    base_digest: str,
    author: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """The revision API as the tests state it: one request object, one answer."""

    return card_authoring.revise_reference_note(
        card_authoring.NoteRevision(
            memory_root=memory,
            card=card,
            number=number,
            note=note,
            base_digest=base_digest,
            author=author,
        ),
        dry_run=dry_run,
    )


class NoteRevisionTests(unittest.TestCase):
    """Rule 6a's revision: one note changes, nothing else does."""

    def test_a_table_row_re_resolves_where_the_revision_keeps_the_anchor(self) -> None:
        """The fails-before case: the installed re-authoring route moves the anchor, the revision cannot."""

        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            code, memory = _converted(Path(raw))
            sidecar = memory / APP_SIDECAR
            card = memory / APP_CARD
            card_bytes, sidecar_bytes = card.read_bytes(), sidecar.read_bytes()
            recorded = _references(memory)["4"]["targets"]
            # The source moves: line 5 no longer holds what reference 4 recorded.
            (code.root / APP).write_text("# moved\n" + APP_SOURCE, encoding="utf-8")
            # A citation row naming [4] is the installed way to re-author that reference: the curator
            # deletes the evidence line and writes the row in its place.
            original = card_bytes.decode("utf-8")
            cited = "- A quoted literal keeps its range. [4]\n"
            self.assertIn(cited, original)
            card.write_text(
                original.replace(cited, "")
                + "\n| Finding | Anchor | Source |\n| --- | --- | --- |\n"
                + "| A quoted literal keeps its range. [4] | `alpha` | src/pkg/app.py:5-5 |\n",
                encoding="utf-8",
            )
            card_authoring.author_card_references(memory, code.root, only="src/pkg/app.py.md")
            reauthored = _references(memory)["4"]["targets"]
            self.assertNotEqual(
                recorded,
                reauthored,
                "the table route left the recorded anchor alone, so this test no longer "
                "demonstrates the gap rule 6a closes",
            )
            # Same pair, restored: the revision keeps exactly what the table route moved.
            card.write_bytes(card_bytes)
            sidecar.write_bytes(sidecar_bytes)
            result = _revise(
                memory,
                card=APP_CARD,
                number=4,
                note="A quoted literal keeps its range, at the line it was read from.",
                base_digest=_digest(sidecar),
                author=LEAF,
            )
            revised = _references(memory)
            self.assertEqual(revised["4"]["targets"], recorded)
            self.assertEqual(
                revised["4"]["note"],
                "A quoted literal keeps its range, at the line it was read from.",
            )
            self.assertEqual(set(revised), set(_references(memory)))
            self.assertEqual(result["reference"], "4")
            self.assertEqual(result["author"], LEAF)
            self.assertTrue(result["changed"])
            self.assertTrue(result["dryRun"] is False)
            self.assertEqual(result["digestAfter"], _digest(sidecar))

    def test_every_other_reference_and_the_card_are_untouched(self) -> None:
        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            _code, memory = _converted(Path(raw))
            sidecar = memory / APP_SIDECAR
            before = parse_json(sidecar.read_text(encoding="utf-8"))
            before_card = (memory / APP_CARD).read_bytes()
            _revise(
                memory,
                card=APP_CARD,
                number=2,
                note="alpha and beta compute the total, read at the file's first commit.",
                base_digest=_digest(sidecar),
                author=LEAF,
            )
            after = parse_json(sidecar.read_text(encoding="utf-8"))
            self.assertEqual(_without_note(after, "2"), _without_note(before, "2"))
            self.assertEqual(set(after["references"]), set(before["references"]))
            self.assertEqual(
                sorted(after["references"]),
                sorted(before["references"], key=int),
                "a number was minted",
            )
            self.assertEqual((memory / APP_CARD).read_bytes(), before_card)

    def test_a_missing_key_is_refused_and_the_sidecar_is_unchanged(self) -> None:
        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            _code, memory = _converted(Path(raw))
            sidecar = memory / APP_SIDECAR
            before = sidecar.read_bytes()
            with self.assertRaises(card_authoring.NoteRevisionRefused) as caught:
                _revise(
                    memory,
                    card=APP_CARD,
                    number=99,
                    note="a note for nothing",
                    base_digest=_digest(sidecar),
                    author=LEAF,
                )
            self.assertEqual(caught.exception.code, "reference-missing")
            self.assertIn("99", caught.exception.detail)
            self.assertEqual(sidecar.read_bytes(), before)

    def test_a_stale_input_is_refused_and_the_sidecar_is_unchanged(self) -> None:
        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            _code, memory = _converted(Path(raw))
            sidecar = memory / APP_SIDECAR
            before = sidecar.read_bytes()
            with self.assertRaises(card_authoring.NoteRevisionRefused) as caught:
                _revise(
                    memory,
                    card=APP_CARD,
                    number=2,
                    note="a note written against other bytes",
                    base_digest="0" * 64,
                    author=LEAF,
                )
            self.assertEqual(caught.exception.code, "stale-input")
            self.assertEqual(sidecar.read_bytes(), before)

    def test_an_empty_note_is_refused(self) -> None:
        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            _code, memory = _converted(Path(raw))
            with self.assertRaises(card_authoring.NoteRevisionRefused) as caught:
                _revise(
                    memory,
                    card=APP_CARD,
                    number=2,
                    note="   \n ",
                    base_digest=_digest(memory / APP_SIDECAR),
                    author=LEAF,
                )
            self.assertEqual(caught.exception.code, "note-empty")

    def test_an_absent_card_and_an_absent_sidecar_are_refused_by_name(self) -> None:
        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            _code, memory = _converted(Path(raw))
            with self.assertRaises(card_authoring.NoteRevisionRefused) as absent:
                _revise(
                    memory,
                    card="onboarding/src/pkg/nothing.py.md",
                    number=1,
                    note="a note for a card that is not there",
                    base_digest="0" * 64,
                    author=LEAF,
                )
            self.assertEqual(absent.exception.code, "card-absent")
            untracked = memory / "onboarding/src/pkg/manual.md"
            untracked.write_text("# manual\n\nNothing anchored here.\n", encoding="utf-8")
            with self.assertRaises(card_authoring.NoteRevisionRefused) as no_sidecar:
                _revise(
                    memory,
                    card="onboarding/src/pkg/manual.md",
                    number=1,
                    note="a note for a card with no sidecar",
                    base_digest="0" * 64,
                    author=LEAF,
                )
            self.assertEqual(no_sidecar.exception.code, "sidecar-absent")

    def test_an_absent_author_is_refused(self) -> None:
        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            _code, memory = _converted(Path(raw))
            with self.assertRaises(card_authoring.NoteRevisionRefused) as caught:
                _revise(
                    memory,
                    card=APP_CARD,
                    number=2,
                    note="a note nobody owns",
                    base_digest=_digest(memory / APP_SIDECAR),
                    author=" ",
                )
            self.assertEqual(caught.exception.code, "author-absent")

    def test_a_card_operand_cannot_leave_the_admitted_memory_tree(self) -> None:
        """Scope admission names the tree; the operand is confined to it, before any read is trusted.

        A sibling memory tree next to this one is a real, readable, converted tree holding the very card
        name asked for. The scope was admitted for this tree alone, so a ``..`` operand, an absolute
        operand and a symlinked operand are each refused by name, and the sibling's bytes are unchanged.
        """

        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _code, memory = _converted(root)
            sibling = root / "sibling-memory"
            sibling.mkdir()
            for name in ("onboarding", "knowledge"):
                (sibling / name).mkdir()
            (sibling / "onboarding" / "app.py.md").write_text("# a card of another tree\n", "utf-8")
            sibling_sidecar = sibling / APP_SIDECAR
            sibling_sidecar.parent.mkdir(parents=True, exist_ok=True)
            sibling_sidecar.write_text(
                json.dumps(
                    {
                        "schema": "ar-file-sidecar/v1",
                        "path": APP_SOURCE,
                        "references": {"1": {"note": "the sibling's own claim", "targets": []}},
                    }
                )
                + "\n",
                "utf-8",
            )
            before = _digest(sibling_sidecar)
            sibling_card = sibling / APP_CARD
            for card, code in (
                (f"../sibling-memory/{APP_CARD}", "card-escapes-memory"),
                (str(sibling_card), "card-escapes-memory"),
            ):
                with self.subTest(card=card):
                    with self.assertRaises(card_authoring.NoteRevisionRefused) as refused:
                        _revise(
                            memory,
                            card=card,
                            number=1,
                            note="a claim written into another tree",
                            base_digest=before,
                            author=LEAF,
                        )
                    self.assertEqual(refused.exception.code, code)
                    self.assertIn(
                        "memory-root-relative path under onboarding/", str(refused.exception)
                    )
                    self.assertEqual(_digest(sibling_sidecar), before)
            link = memory / "onboarding" / "linked"
            link.mkdir(exist_ok=True)
            (link / "app.py.md").symlink_to(sibling_card)
            with self.assertRaises(card_authoring.NoteRevisionRefused) as refused_link:
                _revise(
                    memory,
                    card="onboarding/linked/app.py.md",
                    number=1,
                    note="a claim written through a symlink",
                    base_digest=before,
                    author=LEAF,
                )
            self.assertEqual(refused_link.exception.code, "card-escapes-memory")
            self.assertEqual(_digest(sibling_sidecar), before)

    def test_a_dry_run_writes_nothing_and_previews_the_digest(self) -> None:
        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            _code, memory = _converted(Path(raw))
            sidecar = memory / APP_SIDECAR
            before = sidecar.read_bytes()
            result = _revise(
                memory,
                card=APP_CARD,
                number=3,
                note="The method sits in the holder, as read in this file.",
                base_digest=_digest(sidecar),
                author=LEAF,
                dry_run=True,
            )
            self.assertTrue(result["dryRun"])
            self.assertEqual(result["writeManifest"], WriteManifest().to_dict())
            self.assertEqual(sidecar.read_bytes(), before)
            self.assertNotEqual(result["digestAfter"], result["digestBefore"])

            applied = _revise(
                memory,
                card=APP_CARD,
                number=3,
                note="The method sits in the holder, as read in this file.",
                base_digest=_digest(sidecar),
                author=LEAF,
                dry_run=False,
            )
            self.assertEqual(
                applied["writeManifest"],
                WriteManifest(written=(APP_SIDECAR,)).to_dict(),
            )

        self._assert_structured_authoring_parity_atomicity_and_scaling()

    def _assert_structured_authoring_parity_atomicity_and_scaling(self) -> None:
        with (
            self.subTest("same_note_revision_on_indented_json_writes_zero_bytes"),
            _frozen_git(),
            tempfile.TemporaryDirectory() as raw,
        ):
            _code, memory = _converted(Path(raw))
            sidecar = memory / APP_SIDECAR
            doc = parse_json(sidecar.read_text(encoding="utf-8"))
            same_note = doc["references"]["3"]["note"]
            indented = json.dumps(doc, indent=4) + "\n"
            sidecar.write_text(indented, encoding="utf-8")
            before_bytes = sidecar.read_bytes()
            before_digest = _digest(sidecar)
            noop = _revise(
                memory,
                card=APP_CARD,
                number=3,
                note=same_note,
                base_digest=before_digest,
                author=LEAF,
                dry_run=False,
            )
            self.assertFalse(noop["changed"])
            self.assertEqual(noop["digestAfter"], before_digest)
            self.assertEqual(sidecar.read_bytes(), before_bytes)
            self.assertEqual(noop["writeManifest"], WriteManifest().to_dict())

        with (
            self.subTest("author_structured_references_parity_and_manifests"),
            _frozen_git(),
            tempfile.TemporaryDirectory() as raw,
        ):
            code_table, mem_table = _converted(Path(raw) / "table")
            code_struct, mem_struct = _converted(Path(raw) / "struct")
            (code_table.root / "src/pkg/fresh.py").write_text("# fresh\n", encoding="utf-8")
            (code_struct.root / "src/pkg/fresh.py").write_text("# fresh\n", encoding="utf-8")
            fresh_card = "onboarding/src/pkg/fresh.py.md"
            fresh_sidecar = "onboarding/src/pkg/fresh.py.json"
            base_md = "# Fresh\n\n## Evidence\n"
            cases = [
                ("Alpha ranged.", "`alpha`", f"{APP}:1-6"),
                ("Alpha bare.", "`alpha`", APP),
                ("Alpha mixed.", "`alpha`", f"{APP}; https://example.org/doc"),
                ("Placeholder note without citation.", "", ""),
            ]
            table_rows = "\n".join(f"| {f} | {a} | {s} |" for f, a, s in cases)
            table_md = (
                f"{base_md}\n| Finding | Anchor | Source |\n| --- | --- | --- |\n{table_rows}\n"
            )
            (mem_table / fresh_card).write_text(table_md, encoding="utf-8")
            (mem_struct / fresh_card).write_text(base_md, encoding="utf-8")

            table_report = card_authoring.author_card_references(
                mem_table, code_table.root, only="src/pkg/fresh.py.md"
            )
            self.assertEqual(
                table_report["writeManifest"],
                WriteManifest(written=(fresh_card, fresh_sidecar)).to_dict(),
            )
            cites = [StructuredCitation(finding=f, anchor=a, source=s) for f, a, s in cases]
            dry_manifest = card_authoring.author_structured_references(
                mem_struct, code_struct.root, fresh_card, cites, dry_run=True
            )
            self.assertEqual(dry_manifest, WriteManifest())
            self.assertFalse((mem_struct / fresh_sidecar).exists())

            manifest = card_authoring.author_structured_references(
                mem_struct, code_struct.root, fresh_card, cites
            )
            self.assertEqual(manifest, WriteManifest(written=(fresh_card, fresh_sidecar)))
            self.assertEqual(
                (mem_struct / fresh_card).read_bytes(),
                (mem_table / fresh_card).read_bytes(),
            )
            self.assertEqual(
                (mem_struct / fresh_sidecar).read_bytes(),
                (mem_table / fresh_sidecar).read_bytes(),
            )
            parsed_sc = parse_json((mem_struct / fresh_sidecar).read_text(encoding="utf-8"))
            self.assertEqual(len(parsed_sc["references"]["3"]["targets"]), 2)

            named_manifest = card_authoring.author_structured_references(
                mem_struct,
                code_struct.root,
                fresh_card,
                [
                    StructuredCitation(
                        finding="Alpha named revision. [1]", anchor="`alpha`", source=f"{APP}:1-6"
                    )
                ],
            )
            self.assertEqual(named_manifest, WriteManifest(written=(fresh_card, fresh_sidecar)))
            self.assertIn(
                "- Alpha named revision. [1]",
                (mem_struct / fresh_card).read_text(encoding="utf-8"),
            )
            sc_with_unused = parse_json((mem_struct / fresh_sidecar).read_text(encoding="utf-8"))
            sc_with_unused["references"]["99"] = sc_with_unused["references"]["1"]
            (mem_struct / fresh_sidecar).write_text(
                json.dumps(sc_with_unused, indent=2) + "\n", encoding="utf-8"
            )
            prune_manifest = card_authoring.author_structured_references(
                mem_struct, code_struct.root, fresh_card, []
            )
            self.assertEqual(prune_manifest, WriteManifest(written=(fresh_sidecar,)))
            self.assertNotIn(
                "99",
                parse_json((mem_struct / fresh_sidecar).read_text(encoding="utf-8"))["references"],
            )
        self._assert_structured_fenced_atomic_and_scaling()

    def _assert_structured_fenced_atomic_and_scaling(self) -> None:
        with (
            self.subTest("fenced_code_comment_not_heading_and_visible_markers"),
            _frozen_git(),
            tempfile.TemporaryDirectory() as raw,
        ):
            code, memory = _converted(Path(raw))
            (code.root / "src/pkg/fenced.py").write_text("# fenced\n", encoding="utf-8")
            fenced_card = "onboarding/src/pkg/fenced.py.md"
            fenced_sidecar = "onboarding/src/pkg/fenced.py.json"
            (memory / fenced_card).write_text(
                "# Fenced\n\n## Evidence\n\n```python\n# example\nx = 1\n```\n",
                encoding="utf-8",
            )
            manifest = card_authoring.author_structured_references(
                memory,
                code.root,
                fenced_card,
                [
                    StructuredCitation(
                        finding="Visible after fence.", anchor="`alpha`", source=f"{APP}:1-6"
                    )
                ],
            )
            self.assertEqual(manifest, WriteManifest(written=(fenced_card, fenced_sidecar)))
            card_text = (memory / fenced_card).read_text(encoding="utf-8")
            markers = card_authoring.find_markers(card_text)
            self.assertEqual([m.number for m in markers if m.valid], ["1"])

        with (
            self.subTest("placeholder_only_fresh_card_matches_interactive_authoring"),
            _frozen_git(),
            tempfile.TemporaryDirectory() as raw,
        ):
            root = Path(raw)
            c1, m1 = _converted(root / "structured")
            c2, m2 = _converted(root / "interactive")
            (c1.root / "src/pkg/fresh_placeholder.py").write_text("# p\n", encoding="utf-8")
            (c2.root / "src/pkg/fresh_placeholder.py").write_text("# p\n", encoding="utf-8")
            rel_card = "onboarding/src/pkg/fresh_placeholder.py.md"
            rel_sc = "onboarding/src/pkg/fresh_placeholder.py.json"
            (m1 / rel_card).write_text("# Fresh\n\n## Evidence\n", encoding="utf-8")
            (m2 / rel_card).write_text(
                "# Fresh\n\n## Evidence\n\n"
                "| Finding | Anchor | Source |\n| --- | --- | --- |\n"
                "| Placeholder prose only. | | |\n",
                encoding="utf-8",
            )
            m_struct = card_authoring.author_structured_references(
                m1, c1.root, rel_card, [StructuredCitation(finding="Placeholder prose only.")]
            )
            r_inter = card_authoring.author_card_references(
                m2, c2.root, only="src/pkg/fresh_placeholder.py.md"
            )
            self.assertEqual(m_struct, WriteManifest(written=(rel_card, rel_sc)))
            self.assertEqual(r_inter["writeManifest"], m_struct.to_dict())
            self.assertEqual((m1 / rel_card).read_bytes(), (m2 / rel_card).read_bytes())
            self.assertEqual((m1 / rel_sc).read_bytes(), (m2 / rel_sc).read_bytes())
            self.assertEqual(
                json.loads((m1 / rel_sc).read_text(encoding="utf-8"))["references"], {}
            )

        self._assert_structured_atomic_and_scaling()

    def _assert_structured_atomic_and_scaling(self) -> None:
        with (
            self.subTest("atomic_card_sidecar_rollback_on_first_and_second_write_failure"),
            _frozen_git(),
            tempfile.TemporaryDirectory() as raw,
        ):
            code, memory = _converted(Path(raw))
            (code.root / "src/pkg/atomic_fresh.py").write_text("# atomic\n", encoding="utf-8")
            fresh_card = "onboarding/src/pkg/atomic_fresh.py.md"
            fresh_sidecar = "onboarding/src/pkg/atomic_fresh.py.json"
            fresh_initial = b"# Atomic fresh\n\n## Evidence\n"
            (memory / fresh_card).write_bytes(fresh_initial)
            real_write = card_authoring.atomic_write_text
            calls = 0

            def fail_second(path: Path, text: str) -> None:
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("simulated disk full on sidecar write")
                real_write(path, text)

            with (
                mock.patch.object(card_authoring, "atomic_write_text", side_effect=fail_second),
                self.assertRaises(OSError),
            ):
                card_authoring.author_structured_references(
                    memory,
                    code.root,
                    fresh_card,
                    [
                        StructuredCitation(
                            finding="Fresh rollback.", anchor="`alpha`", source=f"{APP}:1-6"
                        )
                    ],
                )
            self.assertEqual((memory / fresh_card).read_bytes(), fresh_initial)
            self.assertFalse((memory / fresh_sidecar).exists())

            # First-write post-replace _fsync_directory failure on both fresh and existing pairs.
            real_fsync = aw_mod._fsync_directory
            fsync_calls = 0

            def fail_first_fsync(directory: Path) -> None:
                nonlocal fsync_calls
                fsync_calls += 1
                if fsync_calls == 1:
                    raise OSError("simulated dir fsync failure after os.replace")
                real_fsync(directory)

            with (
                mock.patch.object(aw_mod, "_fsync_directory", side_effect=fail_first_fsync),
                self.assertRaises(OSError),
            ):
                card_authoring.author_structured_references(
                    memory,
                    code.root,
                    fresh_card,
                    [
                        StructuredCitation(
                            finding="Fresh fsync fail.", anchor="`alpha`", source=f"{APP}:1-6"
                        )
                    ],
                )
            self.assertEqual((memory / fresh_card).read_bytes(), fresh_initial)
            self.assertFalse((memory / fresh_sidecar).exists())

            existing_card_before = (memory / APP_CARD).read_bytes()
            existing_sc_before = (memory / APP_SIDECAR).read_bytes()
            calls = 0
            with (
                mock.patch.object(card_authoring, "atomic_write_text", side_effect=fail_second),
                self.assertRaises(OSError),
            ):
                card_authoring.author_structured_references(
                    memory,
                    code.root,
                    APP_CARD,
                    [
                        StructuredCitation(
                            finding="Existing rollback.", anchor="`alpha`", source=f"{APP}:1-6"
                        )
                    ],
                )
            self.assertEqual((memory / APP_CARD).read_bytes(), existing_card_before)
            self.assertEqual((memory / APP_SIDECAR).read_bytes(), existing_sc_before)

            fsync_calls = 0
            with (
                mock.patch.object(aw_mod, "_fsync_directory", side_effect=fail_first_fsync),
                self.assertRaises(OSError),
            ):
                card_authoring.author_structured_references(
                    memory,
                    code.root,
                    APP_CARD,
                    [
                        StructuredCitation(
                            finding="Existing fsync fail.", anchor="`alpha`", source=f"{APP}:1-6"
                        )
                    ],
                )
            self.assertEqual((memory / APP_CARD).read_bytes(), existing_card_before)
            self.assertEqual((memory / APP_SIDECAR).read_bytes(), existing_sc_before)
        self._assert_structured_linear_scaling()

    def _assert_structured_linear_scaling(self) -> None:
        with (
            self.subTest("structured_authoring_scales_linearly_without_quadratic_marker_scans"),
            _frozen_git(),
            tempfile.TemporaryDirectory() as raw,
        ):
            code, memory = _converted(Path(raw))
            for count in (10, 100):
                (code.root / f"src/pkg/scale_{count}.py").write_text("# scale\n", encoding="utf-8")
                card_rel = f"onboarding/src/pkg/scale_{count}.py.md"
                (memory / card_rel).write_text("# Scale\n\n## Evidence\n", encoding="utf-8")
                batch = [
                    StructuredCitation(finding=f"Item {i}.", anchor="`alpha`", source=f"{APP}:1-6")
                    for i in range(count)
                ]
                rev_visits = 0

                def _counting_reversed(seq: Any) -> Any:
                    nonlocal rev_visits
                    for item in reversed(seq):
                        rev_visits += 1
                        yield item

                with (
                    mock.patch.object(
                        card_authoring, "unfenced_lines", wraps=card_authoring.unfenced_lines
                    ) as unf_spy,
                    mock.patch.object(
                        card_authoring, "_scan_markers", wraps=card_authoring._scan_markers
                    ) as scan_spy,
                    mock.patch.object(
                        card_authoring, "find_markers", wraps=card_authoring.find_markers
                    ) as old_spy,
                    mock.patch.object(mk_mod, "reversed", _counting_reversed, create=True),
                ):
                    card_authoring.author_structured_references(memory, code.root, card_rel, batch)
                self.assertEqual(unf_spy.call_count, 1)
                self.assertEqual(scan_spy.call_count, 2)
                self.assertEqual(old_spy.call_count, 0)
                self.assertEqual(rev_visits, 0)
                rendered = (memory / card_rel).read_text(encoding="utf-8")
                self.assertEqual(
                    card_authoring._scan_markers(rendered), mk_mod.find_markers(rendered)
                )


def _runtime_config(root: Path) -> McpRuntimeConfig:
    coord = root / "coordination"
    return McpRuntimeConfig(
        config_path=root / "settings.json",
        coordination_root=coord,
        workspace_root=root,
        transcript_root=coord / "transcripts",
    )


class NoteRevisionToolTests(unittest.TestCase):
    """The application route: the leaf's own memory worktree, the leaf recorded as author."""

    def test_the_tool_revises_one_note_and_records_the_contracts_leaf(self) -> None:
        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            code, memory = _converted(Path(raw))
            sidecar = memory / APP_SIDECAR
            with mock.patch.object(
                memory_tools, "_leaf_memory_writer_scope", return_value=_leaf_scope(memory, code)
            ):
                result = memory_tools.citation_note_revision_tool(
                    _runtime_config(Path(raw)),
                    repo_id="demo",
                    contract_path="contract.md",
                    card=APP_CARD,
                    reference=7,
                    note="The test proves alpha, at the test file's first commit.",
                    base_digest=_digest(sidecar),
                )
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["operation"], "citation_note_revision")
            self.assertEqual(result["author"], LEAF)
            self.assertEqual(result["reference"], "7")
            self.assertEqual(
                parse_json(sidecar.read_text(encoding="utf-8"))["references"]["7"]["note"],
                "The test proves alpha, at the test file's first commit.",
            )
        self._assert_brief_refresh_and_problem_surfacing()

    def _assert_brief_refresh_and_problem_surfacing(self) -> None:
        with (
            self.subTest("changed_non_dry_run_refreshes_brief"),
            _frozen_git(),
            tempfile.TemporaryDirectory() as raw,
        ):
            code, memory = _converted(Path(raw))
            ignore_briefs(memory)
            sidecar = memory / APP_SIDECAR
            cfg = _runtime_config(Path(raw))
            with mock.patch.object(
                memory_tools, "_leaf_memory_writer_scope", return_value=_leaf_scope(memory, code)
            ):
                result = memory_tools.citation_note_revision_tool(
                    cfg,
                    repo_id="demo",
                    contract_path="contract.md",
                    card=APP_CARD,
                    reference=7,
                    note="Refreshed brief note.",
                    base_digest=_digest(sidecar),
                )
            self.assertTrue(result["ok"], result)
            self.assertNotIn("briefsProblem", result)
            brief = memory / "briefs" / f"{APP}.md"
            self.assertTrue(brief.is_file())
            self.assertEqual(tree_named(brief), directory_key(memory))
            self.assertIn(f"briefs/{APP}.md", result["writeManifest"]["written"])

        self._assert_brief_manifest_merge()

        with (
            self.subTest("dry_run_and_unchanged_skip_brief_refresh"),
            _frozen_git(),
            tempfile.TemporaryDirectory() as raw,
        ):
            code, memory = _converted(Path(raw))
            ignore_briefs(memory)
            sidecar = memory / APP_SIDECAR
            cfg = _runtime_config(Path(raw))
            current_note = parse_json(sidecar.read_text(encoding="utf-8"))["references"]["7"][
                "note"
            ]
            with (
                mock.patch.object(
                    memory_tools,
                    "_leaf_memory_writer_scope",
                    return_value=_leaf_scope(memory, code),
                ),
                mock.patch.object(
                    memory_tools,
                    "after_memory_files_written",
                    wraps=memory_tools.after_memory_files_written,
                ) as refresh_spy,
            ):
                dry = memory_tools.citation_note_revision_tool(
                    cfg,
                    repo_id="demo",
                    contract_path="contract.md",
                    card=APP_CARD,
                    reference=7,
                    note="Preview only.",
                    base_digest=_digest(sidecar),
                    dry_run=True,
                )
                noop = memory_tools.citation_note_revision_tool(
                    cfg,
                    repo_id="demo",
                    contract_path="contract.md",
                    card=APP_CARD,
                    reference=7,
                    note=current_note,
                    base_digest=_digest(sidecar),
                    dry_run=False,
                )
            self.assertTrue(dry["ok"] and dry["changed"])
            self.assertTrue(noop["ok"] and not noop["changed"])
            self.assertEqual(refresh_spy.call_count, 0)
            self.assertFalse((memory / "briefs").exists())

        with (
            self.subTest("briefs_problem_surfaces_in_tool_and_payload"),
            _frozen_git(),
            tempfile.TemporaryDirectory() as raw,
        ):
            code, memory = _converted(Path(raw))
            sidecar = memory / APP_SIDECAR
            cfg = _runtime_config(Path(raw))
            with mock.patch.object(
                memory_tools, "_leaf_memory_writer_scope", return_value=_leaf_scope(memory, code)
            ):
                answer = mcp_memory_tools.citation_note_revision_payload(
                    cfg,
                    "demo",
                    "contract.md",
                    card=APP_CARD,
                    reference=7,
                    note="Revised without briefs ignore rule.",
                    base_digest=_digest(sidecar),
                )
            self.assertTrue(answer["ok"], answer)
            self.assertIn("effective /briefs/ rule", answer.get("briefsProblem", ""))
            assert_production_answer(self, "citation_note_revision", answer)

    def _assert_brief_manifest_merge(self) -> None:
        with (
            self.subTest("brief_refresh_merges_existing_manifest_preserving_all_fields"),
            _frozen_git(),
            tempfile.TemporaryDirectory() as raw,
        ):
            code, memory = _converted(Path(raw))
            ignore_briefs(memory)
            sidecar = memory / APP_SIDECAR
            cfg = _runtime_config(Path(raw))
            orig_revise = card_authoring.revise_reference_note

            def _revise_with_extra(rev: Any, *, dry_run: bool = False) -> dict[str, Any]:
                out = orig_revise(rev, dry_run=dry_run)
                wm = WriteManifest.model_validate(out["writeManifest"])
                out["writeManifest"] = wm.merge(
                    WriteManifest(
                        removed=("onboarding/old.md",),
                        external_written=("tasks/demo/leaf.json",),
                    )
                ).to_dict()
                return out

            with (
                mock.patch.object(
                    memory_tools,
                    "_leaf_memory_writer_scope",
                    return_value=_leaf_scope(memory, code),
                ),
                mock.patch.object(
                    card_authoring, "revise_reference_note", side_effect=_revise_with_extra
                ),
            ):
                merged = memory_tools.citation_note_revision_tool(
                    cfg,
                    repo_id="demo",
                    contract_path="contract.md",
                    card=APP_CARD,
                    reference=7,
                    note="Merged manifest note.",
                    base_digest=_digest(sidecar),
                )
            self.assertTrue(merged["ok"], merged)
            wm_out = merged["writeManifest"]
            self.assertIn(APP_SIDECAR, wm_out["written"])
            self.assertIn(f"briefs/{APP}.md", wm_out["written"])
            self.assertEqual(wm_out["removed"], ["onboarding/old.md"])
            self.assertEqual(wm_out["external_written"], ["tasks/demo/leaf.json"])

    def test_the_tool_refuses_a_stale_input_with_a_named_code(self) -> None:
        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            code, memory = _converted(Path(raw))
            with mock.patch.object(
                memory_tools, "_leaf_memory_writer_scope", return_value=_leaf_scope(memory, code)
            ):
                result = memory_tools.citation_note_revision_tool(
                    _runtime_config(Path(raw)),
                    repo_id="demo",
                    contract_path="contract.md",
                    card=APP_CARD,
                    reference=2,
                    note="a note against other bytes",
                    base_digest="f" * 64,
                )
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], "stale-input")
            self.assertEqual(result["nextAction"], "citation_note_revision")

    def test_unconverted_memory_is_refused_with_the_legacy_code(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "onboarding").mkdir()
            scope = SimpleNamespace(
                repo_id="demo",
                onboarding_root=root / "onboarding",
                code_root=root / "code",
                contract=SimpleNamespace(leaf_id=LEAF, worktree_name="l191"),
            )
            with mock.patch.object(memory_tools, "_leaf_memory_writer_scope", return_value=scope):
                result = memory_tools.citation_note_revision_tool(
                    _runtime_config(root),
                    repo_id="demo",
                    contract_path="contract.md",
                    card=APP_CARD,
                    reference=1,
                    note="a note for a tree that is not converted",
                    base_digest="0" * 64,
                )
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], memory_tools.LEGACY_FORMAT_CODE)


class MechanicalNonRewriteTests(unittest.TestCase):
    """Rule 6a: re-pointing an anchor leaves its note exactly as it was."""

    def test_a_repoint_changes_the_anchor_and_not_the_note(self) -> None:
        with _frozen_git(), tempfile.TemporaryDirectory() as raw:
            code, memory = _converted(Path(raw))
            ignore_briefs(memory)
            self.assertTrue(briefs_ignored(memory))
            before = _references(memory)
            note = before["3"]["note"].encode("utf-8")
            anchor = before["3"]["targets"][0]["anchor"]["blob"]
            # A pure move: the blob changes, the symbol's bytes do not.
            (code.root / APP).write_text("# moved\n" + APP_SOURCE, encoding="utf-8")
            with mock.patch.object(
                memory_tools, "_leaf_memory_writer_scope", return_value=_leaf_scope(memory, code)
            ):
                # The coordination root holds the read index the briefs are written from
                # after the fix.
                result = memory_tools.citation_fix_tool(
                    _runtime_config(Path(raw)),
                    repo_id="demo",
                    contract_path="contract.md",
                    operation_scope=CitationOperationScope(document="src/pkg/app.py.md"),
                )
            self.assertTrue(result["ok"], result)
            after = _references(memory)
            self.assertNotEqual(after["3"]["targets"][0]["anchor"]["blob"], anchor)
            self.assertEqual(after["3"]["note"].encode("utf-8"), note)
            self.assertNotIn("briefsProblem", result)
            brief = memory / "briefs" / f"{APP}.md"
            self.assertTrue(brief.is_file(), sorted((memory / "briefs").rglob("*")))
            self.assertTrue(briefs_ignored(memory))
            self.assertEqual(tree_named(brief), directory_key(memory))
            self.assertNotIn("**moved**", brief.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
