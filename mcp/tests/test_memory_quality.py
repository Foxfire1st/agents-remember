from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast

MCP_SRC = Path(__file__).resolve().parents[1] / "src"
MCP_TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(MCP_SRC))
sys.path.insert(0, str(MCP_TESTS))

from agents_remember.kernel.coordination_context_resolver import StorageSettings
from agents_remember.memory_quality.check import (
    BEFORE_METADATA_REFRESH_CHECKS,
    run_memory_quality_check,
)
from agents_remember.memory_quality.integrity.check_missing_onboarding import (
    check_missing_onboarding,
    parse_raw_diff_tree,
)
from agents_remember.memory_quality.memory_census import _Census, _Tree, build_memory_census
from agents_remember.memory_quality.memory_census_scope import (
    MemoryCensusCodeInput,
    MemoryCensusPathChange,
    MemoryCensusScope,
)
from agents_remember.memory_quality.style.document_shape import entity_catalog_alignment
from agents_remember.models.lifecycles.memory_candidate import MemoryCandidatePairIdentity


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def write_file_level_onboarding(
    path: Path,
    *,
    source_path: str,
    commit_hash: str,
    commit_date: str,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(
            [
                f"# {source_path}",
                "",
                "| Field                  | Value                                      |",
                "| ---------------------- | ------------------------------------------ |",
                "| repository             | agents-remember                         |",
                f"| path                   | `{source_path}` |",
                "| doc_type               | `file-level-onboarding`                    |",
                f"| lastVerifiedCommitHash | `{commit_hash}` |",
                f"| lastVerifiedCommitDate | {commit_date} |",
                "",
                "## Purpose",
                "",
                "Fixture onboarding.",
                "",
                "## Update History",
                "",
                "- 2026-05-24T00:37+02:00: Created fixture onboarding.",
                "",
            ]
        ),
        encoding="utf-8",
    )


def write_entity_catalog(path: Path, *, inventory: list[str], fingerprints: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    inventory_lines = [line for name in inventory for line in (f"### `{name}`", "", "Fixture.", "")]
    fingerprint_lines = [
        f"| `{name}` | `git-blob-set-sha256-v1` | `abc` | `README.md` |" for name in fingerprints
    ]
    path.write_text(
        "\n".join(
            [
                "# Repository Entity Catalog",
                "",
                "## Entity Inventory",
                "",
                *inventory_lines,
                "## Entity Fingerprints",
                "",
                "| Entity | Algorithm | Fingerprint | Evidence Paths |",
                "| --- | --- | --- | --- |",
                *fingerprint_lines,
                "",
            ]
        ),
        encoding="utf-8",
    )


class MemoryQualityTests(unittest.TestCase):
    def test_census_accepts_repaired_current_onboarding_metadata(self) -> None:
        source = "mcp/src/agents_remember/application/memory_quality/census.py"
        path = f"onboarding/{source}.md"

        def run_case(
            historical: dict[str, str] | None,
            current: dict[str, str] | None,
            *,
            before_present: bool = True,
            after_present: bool = True,
            required: bool = False,
        ) -> _Census:
            with tempfile.TemporaryDirectory() as tmp_dir:
                root = Path(tmp_dir)
                before = SimpleNamespace(
                    root=root,
                    members={path: "100644"} if before_present else {},
                )
                after = SimpleNamespace(
                    root=root,
                    members={path: "100644"} if after_present else {},
                )
                scope = SimpleNamespace(
                    pair_identity=SimpleNamespace(repoId="demo"),
                    memory_paths=(path,),
                )
                code_after = SimpleNamespace(members={source: "100644"})
                census = _Census(
                    cast(MemoryCensusScope, scope),
                    StorageSettings(),
                    cast(_Tree, before),
                    cast(_Tree, after),
                    "onboarding",
                    code_after=cast(_Tree, code_after),
                )
                documents = (
                    {path: historical} if historical is not None else {},
                    {path: current} if current is not None else {},
                )
                census.sidecars(source, documents, required=required)
                census.edited_documents(documents)
                return census

        canonical = {
            "doc_type": "file-level-onboarding",
            "path": source,
            "lastVerifiedCommitHash": "",
            "lastVerifiedCommitDate": "",
        }
        self.assertEqual(
            run_case({}, canonical).blockers,
            [],
        )
        self.assertEqual(
            run_case(
                {"doc_type": "repo-overview", "sourceRoute": "mcp"},
                canonical,
            ).blockers,
            [],
        )
        self.assertEqual(
            run_case(
                {"doc_type": "file-level-onboarding", "path": "mcp/src/old.py"},
                canonical,
            ).blockers,
            [],
        )
        malformed = run_case(
            {},
            {"doc_type": "file-level-onboarding", "path": "mcp/src/other.py"},
        )
        self.assertTrue(malformed.blockers)
        self.assertEqual(run_case({}, canonical).blockers, [])
        new_card = run_case(
            None,
            canonical,
            before_present=False,
            required=True,
        )
        self.assertEqual(new_card.blockers, [])
        self.assertIn(path, {row.identity.memoryRootRelativePath for row in new_card.rows.values()})
        missing_new_card = run_case(
            None,
            None,
            before_present=False,
            after_present=False,
            required=True,
        )
        self.assertIn("missing", {blocker.code for blocker in missing_new_card.blockers})

        entity_path = "onboarding/entities.md"
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            tree = SimpleNamespace(root=root, members={entity_path: "100644"})
            scope = SimpleNamespace(
                pair_identity=SimpleNamespace(repoId="demo"),
                memory_paths=(entity_path,),
            )
            census = _Census(
                cast(MemoryCensusScope, scope),
                StorageSettings(),
                cast(_Tree, tree),
                cast(_Tree, tree),
                "onboarding",
                code_after=cast(_Tree, SimpleNamespace(members={})),
            )
            entity_documents = (
                {entity_path: {"doc_type": "repo-entity-catalog"}},
                {entity_path: {"doc_type": "repo-entity-catalog"}},
            )
            census.edited_documents(entity_documents)
            self.assertEqual(census.blockers, [])

    def test_census_repaired_old_association_does_not_veto_current_mapping(self) -> None:
        source = "mcp/src/agents_remember/application/memory_quality/census.py"
        path = f"onboarding/{source}.md"
        old_source = "mcp/src/agents_remember/application/memory_quality/old.py"
        canonical = {"doc_type": "file-level-onboarding", "path": source}
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            tree = SimpleNamespace(root=root, members={path: "100644"})
            scope = SimpleNamespace(
                pair_identity=SimpleNamespace(repoId="demo"),
                memory_paths=(path,),
            )
            census = _Census(
                cast(MemoryCensusScope, scope),
                StorageSettings(),
                cast(_Tree, tree),
                cast(_Tree, tree),
                "onboarding",
                code_after=cast(_Tree, SimpleNamespace(members={source: "100644"})),
            )
            repaired_documents = (
                {path: {"doc_type": "file-level-onboarding", "path": old_source}},
                {path: canonical},
            )
            census.sidecars(old_source, repaired_documents, required=False)
            census.sidecars(source, repaired_documents, required=False)
            census.edited_documents(repaired_documents)
            self.assertEqual(census.blockers, [])

    def test_census_retains_historical_removal_row_without_mapping_validation(self) -> None:
        source = "mcp/src/agents_remember/application/memory_quality/removed.py"
        path = f"onboarding/{source}.md"
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            before = SimpleNamespace(root=root, members={path: "100644"})
            after = SimpleNamespace(root=root, members={})
            scope = SimpleNamespace(
                pair_identity=SimpleNamespace(repoId="demo"),
                memory_paths=(path,),
            )
            census = _Census(
                cast(MemoryCensusScope, scope),
                StorageSettings(),
                cast(_Tree, before),
                cast(_Tree, after),
                "onboarding",
                code_after=cast(_Tree, SimpleNamespace(members={})),
            )
            removed_documents = (
                {path: {"doc_type": "file-level-onboarding", "path": source}},
                {},
            )
            census.sidecars(source, removed_documents, required=False)
            census.edited_documents(removed_documents)
            self.assertNotIn(
                "removal-disposition-required",
                {blocker.code for blocker in census.blockers},
            )
            self.assertEqual(
                [row.expectedFinalPresence for row in census.rows.values()],
                ["absent"],
            )
        self._assert_orphan_card_and_uncovered_source_blockers()

    def _init_census_coverage_repos(self, root: Path) -> tuple[Path, Path, str, str, str, str]:
        code_repo, mem_repo = root / "code", root / "memory"
        for repo in (code_repo, mem_repo):
            repo.mkdir()
            run_git(repo, ["init", "-q", "-b", "main"])
            run_git(repo, ["config", "user.email", "fixture@example.invalid"])
            run_git(repo, ["config", "user.name", "Fixture"])
        (code_repo / "src").mkdir()
        (code_repo / "src" / "real.py").write_text("x = 1\n", encoding="utf-8")
        (code_repo / "src" / "link.py").symlink_to("real.py")
        run_git(code_repo, ["add", "-A"])
        run_git(code_repo, ["commit", "-q", "-m", "code"])
        code_tree = git_output(code_repo, ["rev-parse", "HEAD^{tree}"])
        commit_hash = git_output(code_repo, ["rev-parse", "HEAD"])
        commit_date = git_output(code_repo, ["show", "-s", "--format=%cI", "HEAD"])
        base = self._commit_census_cards(
            mem_repo,
            {
                "onboarding/src/real.py.md": "src/real.py",
                "onboarding/src/gone.py.md": "src/gone.py",
                "onboarding/old/real.py.md": "src/real.py",
            },
            commit_hash,
            commit_date,
        )
        return code_repo, mem_repo, code_tree, commit_hash, commit_date, base

    @staticmethod
    def _commit_census_cards(
        mem_repo: Path,
        files: dict[str, str | None],
        commit_hash: str,
        commit_date: str,
    ) -> str:
        for rel, src in files.items():
            target = mem_repo / rel
            if src is None:
                target.unlink(missing_ok=True)
            else:
                write_file_level_onboarding(
                    target,
                    source_path=src,
                    commit_hash=commit_hash,
                    commit_date=commit_date,
                )
        run_git(mem_repo, ["add", "-A"])
        run_git(mem_repo, ["commit", "-q", "--allow-empty", "-m", "cards"])
        return git_output(mem_repo, ["rev-parse", "HEAD"])

    @staticmethod
    def _typed_census_scope(
        code_repo: Path,
        mem_repo: Path,
        commits: tuple[str, str, str, str],
        changes: tuple[tuple[MemoryCensusPathChange, ...], tuple[str, ...]],
    ) -> MemoryCensusScope:
        code_base, code_head, code_tree, mem_base = commits
        working_changes, edited = changes
        pair = MemoryCandidatePairIdentity(
            repoId="demo",
            contractPath=str(mem_repo / "contract.md"),
            contractDigest="0" * 64,
            codeRoot=str(code_repo),
            memoryRoot=str(mem_repo),
            codeSourceBranch="main",
            codeWorkBranch="work/demo",
            codeBaseCommit=code_base,
            memorySourceBranch="main",
            memoryWorkBranch="work/demo",
            memoryBaseCommit=mem_base,
            onboardingRoot=str(mem_repo / "onboarding"),
            ledgerPath=str(mem_repo / "ledger.json"),
        )
        code_input = MemoryCensusCodeInput(
            mode="future-code",
            pairIdentity=pair,
            observedCodeHead=code_head,
            codeBaseCommit=code_base,
            targetCodeTree=code_tree,
        )
        after_commit = git_output(mem_repo, ["rev-parse", "HEAD"])
        return MemoryCensusScope(
            pair_identity=pair,
            code_input=code_input,
            memory_candidate_tree=after_commit,
            memory_baseline_commit=mem_base,
            verified_code_commit=None,
            working_changes=working_changes,
            committed_changes=(),
            memory_changes=tuple(MemoryCensusPathChange("M", path, path) for path in edited),
            memory_comparison_tree=mem_base,
        )

    def _assert_orphan_card_and_uncovered_source_blockers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            code_repo, mem_repo, code_tree, commit_hash, commit_date, base = (
                self._init_census_coverage_repos(Path(tmp_dir))
            )

            def run_census(
                edited: tuple[str, ...],
                *,
                settings: StorageSettings | None = None,
                working_changes: tuple[MemoryCensusPathChange, ...] = (),
            ) -> list[tuple[str, str | None]]:
                scope = self._typed_census_scope(
                    code_repo,
                    mem_repo,
                    (commit_hash, commit_hash, code_tree, base),
                    (working_changes, edited),
                )
                result = build_memory_census(scope, settings=settings or StorageSettings())
                return [(b.code, b.sourcePath) for b in result.blockers]

            with self.subTest("new_card_missing_and_symlink_sources_block_orphan"):
                self._commit_census_cards(
                    mem_repo,
                    {
                        "onboarding/src/ghost.py.md": "src/ghost.py",
                        "onboarding/src/link.py.md": "src/link.py",
                    },
                    commit_hash,
                    commit_date,
                )
                blockers = run_census(("onboarding/src/ghost.py.md", "onboarding/src/link.py.md"))
                self.assertIn(("orphan-onboarding-card", "src/ghost.py"), blockers)
                self.assertIn(("orphan-onboarding-card", "src/link.py"), blockers)

            run_git(mem_repo, ["reset", "--hard", "-q", base])
            with self.subTest("existing_card_edited_for_deleted_source_allowed"):
                self._commit_census_cards(
                    mem_repo, {"onboarding/src/gone.py.md": "src/gone.py"}, commit_hash, commit_date
                )
                self.assertNotIn(
                    "orphan-onboarding-card",
                    {c for c, _ in run_census(("onboarding/src/gone.py.md",))},
                )

            run_git(mem_repo, ["reset", "--hard", "-q", base])
            with self.subTest("deleted_base_card_for_regular_source_blocks_uncovered"):
                self._commit_census_cards(
                    mem_repo, {"onboarding/src/real.py.md": None}, commit_hash, commit_date
                )
                self.assertIn(
                    ("uncovered-source", "src/real.py"),
                    run_census(("onboarding/src/real.py.md",)),
                )

            with self.subTest("deleted_base_card_disabled_or_inline_storage_allowed"):
                for mode in ("disabled", "inline"):
                    blockers = run_census(
                        ("onboarding/src/real.py.md",),
                        settings=StorageSettings(mode=mode, default=mode),
                    )
                    self.assertNotIn(("uncovered-source", "src/real.py"), blockers)

            run_git(mem_repo, ["reset", "--hard", "-q", base])
            with self.subTest("deleted_base_card_for_deleted_source_allowed"):
                self._commit_census_cards(
                    mem_repo, {"onboarding/src/gone.py.md": None}, commit_hash, commit_date
                )
                self.assertNotIn(
                    ("uncovered-source", "src/gone.py"),
                    run_census(("onboarding/src/gone.py.md",)),
                )

            run_git(mem_repo, ["reset", "--hard", "-q", base])
            with self.subTest("deleted_misplaced_card_with_canonical_present_allowed"):
                self._commit_census_cards(
                    mem_repo, {"onboarding/old/real.py.md": None}, commit_hash, commit_date
                )
                self.assertNotIn(
                    ("uncovered-source", "src/real.py"),
                    run_census(("onboarding/old/real.py.md",)),
                )

            run_git(mem_repo, ["reset", "--hard", "-q", base])
            with self.subTest("new_card_for_regular_source_allowed"):
                (code_repo / "src" / "fresh.py").write_text("y = 2\n", encoding="utf-8")
                run_git(code_repo, ["add", "-A"])
                run_git(code_repo, ["commit", "-q", "-m", "add fresh"])
                code_tree = git_output(code_repo, ["rev-parse", "HEAD^{tree}"])
                self._commit_census_cards(
                    mem_repo,
                    {"onboarding/src/fresh.py.md": "src/fresh.py"},
                    commit_hash,
                    commit_date,
                )
                self.assertNotIn(
                    ("orphan-onboarding-card", "src/fresh.py"),
                    run_census(("onboarding/src/fresh.py.md",)),
                )

            self._assert_added_symlink_and_regular_file_control(
                code_repo, mem_repo, (commit_hash, code_tree, commit_date, base)
            )
            self._assert_check_missing_onboarding_regular_file_parity()

    def _assert_added_symlink_and_regular_file_control(
        self,
        code_repo: Path,
        mem_repo: Path,
        meta: tuple[str, str, str, str],
    ) -> None:
        commit_hash, code_tree, commit_date, base = meta
        code_head = git_output(code_repo, ["rev-parse", "HEAD"])
        symlink_changes = (MemoryCensusPathChange("A", None, "src/link.py"),)
        regular_changes = (MemoryCensusPathChange("A", None, "src/fresh.py"),)

        run_git(mem_repo, ["reset", "--hard", "-q", base])
        with self.subTest("added_tracked_symlink_and_regular_file_control"):
            without_card = build_memory_census(
                self._typed_census_scope(
                    code_repo,
                    mem_repo,
                    (commit_hash, code_head, code_tree, base),
                    (symlink_changes, ()),
                ),
                settings=StorageSettings(),
            )
            self.assertEqual(without_card.blockers, ())
            self.assertEqual(without_card.unonboarded, ())

            self._commit_census_cards(
                mem_repo,
                {"onboarding/src/link.py.md": "src/link.py"},
                commit_hash,
                commit_date,
            )
            with_link_card = build_memory_census(
                self._typed_census_scope(
                    code_repo,
                    mem_repo,
                    (commit_hash, code_head, code_tree, base),
                    (symlink_changes, ("onboarding/src/link.py.md",)),
                ),
                settings=StorageSettings(),
            )
            link_card_blockers = [(b.code, b.sourcePath) for b in with_link_card.blockers]
            self.assertIn(("orphan-onboarding-card", "src/link.py"), link_card_blockers)
            self.assertNotIn("missing", {code for code, _ in link_card_blockers})

            run_git(mem_repo, ["reset", "--hard", "-q", base])
            regular_missing = build_memory_census(
                self._typed_census_scope(
                    code_repo,
                    mem_repo,
                    (commit_hash, code_head, code_tree, base),
                    (regular_changes, ()),
                ),
                settings=StorageSettings(),
            )
            self.assertIn(
                ("missing", "src/fresh.py"),
                [(b.code, b.sourcePath) for b in regular_missing.blockers],
            )
            self._commit_census_cards(
                mem_repo,
                {"onboarding/src/fresh.py.md": "src/fresh.py"},
                commit_hash,
                commit_date,
            )
            with_regular_card = build_memory_census(
                self._typed_census_scope(
                    code_repo,
                    mem_repo,
                    (commit_hash, code_head, code_tree, base),
                    (regular_changes, ("onboarding/src/fresh.py.md",)),
                ),
                settings=StorageSettings(),
            )
            self.assertEqual(with_regular_card.blockers, ())

            inline_settings = StorageSettings(mode="inline", default="inline")
            inline_link = build_memory_census(
                self._typed_census_scope(
                    code_repo,
                    code_repo,
                    (commit_hash, code_head, code_tree, commit_hash),
                    (symlink_changes, ()),
                ),
                settings=inline_settings,
            )
            self.assertEqual(inline_link.blockers, ())
            self.assertEqual(inline_link.unonboarded, ())
            inline_regular = build_memory_census(
                self._typed_census_scope(
                    code_repo,
                    code_repo,
                    (commit_hash, code_head, code_tree, commit_hash),
                    (regular_changes, ()),
                ),
                settings=inline_settings,
            )
            self.assertIn(
                ("missing", "src/fresh.py"),
                [(b.code, b.sourcePath) for b in inline_regular.blockers],
            )

    def _assert_check_missing_onboarding_regular_file_parity(self) -> None:
        with (
            self.subTest("check_missing_onboarding_excludes_symlink_and_includes_regular_file"),
            tempfile.TemporaryDirectory() as tmp_dir,
        ):
            root = Path(tmp_dir)
            code_repo = root / "code"
            onboarding = root / "memory" / "onboarding"
            code_repo.mkdir(parents=True)
            onboarding.mkdir(parents=True)
            run_git(code_repo, ["init", "-q", "-b", "main"])
            run_git(code_repo, ["config", "user.email", "fixture@example.invalid"])
            run_git(code_repo, ["config", "user.name", "Fixture"])
            (code_repo / "src").mkdir()
            (code_repo / "src" / "real.py").write_text("x = 1\n", encoding="utf-8")
            (code_repo / "src" / "old_regular.py").write_text(
                "def move_me():\n    return 42\n", encoding="utf-8"
            )
            (code_repo / "src" / "old_link.py").symlink_to("real.py")
            run_git(code_repo, ["add", "-A"])
            run_git(code_repo, ["commit", "-q", "-m", "base"])

            (code_repo / "src" / "added_link.py").symlink_to("real.py")
            (code_repo / "src" / "old_link.py").rename(code_repo / "src" / "renamed_link.py")
            (code_repo / "src" / "added_regular.py").write_text("y = 2\n", encoding="utf-8")
            script = code_repo / "src" / "run.sh"
            script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
            script.chmod(0o755)
            (code_repo / "src" / "old_regular.py").rename(code_repo / "src" / "renamed_regular.py")

            result = check_missing_onboarding(
                code_repository_root=code_repo,
                onboarding_root=onboarding,
                settings=StorageSettings(),
            )
            missing_sources = {row["sourceFile"] for row in result["missing"]}
            expected_regular = {"src/added_regular.py", "src/renamed_regular.py", "src/run.sh"}
            self.assertFalse(result["ok"])
            self.assertEqual(missing_sources, expected_regular)
            self.assertEqual(result["sourceCount"], len(expected_regular))
            self.assertEqual(result["missingCount"], len(expected_regular))

            for source in expected_regular:
                card = onboarding / f"{source}.md"
                card.parent.mkdir(parents=True, exist_ok=True)
                card.write_text(f"# {source}\n", encoding="utf-8")
            rechecked = check_missing_onboarding(
                code_repository_root=code_repo,
                onboarding_root=onboarding,
                settings=StorageSettings(),
            )
            self.assertTrue(rechecked["ok"])
            self.assertEqual(rechecked["sourceCount"], len(expected_regular))
            self.assertEqual(rechecked["missingCount"], 0)

            raw_with_submodule = (
                ":000000 160000 " + "0" * 40 + " " + "1" * 40 + " A\0vendor/sub\0"
                ":000000 120000 " + "0" * 40 + " " + "2" * 40 + " A\0src/link.py\0"
                ":000000 100644 " + "0" * 40 + " " + "3" * 40 + " A\0src/ok.py\0"
            )
            self.assertEqual(parse_raw_diff_tree(raw_with_submodule), ["src/ok.py"])

    def test_census_move_retains_old_and_new_rows(self) -> None:
        old_source = "mcp/src/agents_remember/application/memory_quality/old.py"
        new_source = "mcp/src/agents_remember/application/memory_quality/new.py"
        old_path = f"onboarding/{old_source}.md"
        new_path = f"onboarding/{new_source}.md"
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            before = SimpleNamespace(root=root, members={old_path: "100644"})
            after = SimpleNamespace(root=root, members={new_path: "100644"})
            scope = SimpleNamespace(
                pair_identity=SimpleNamespace(repoId="demo"),
                memory_paths=(old_path, new_path),
            )
            census = _Census(
                cast(MemoryCensusScope, scope),
                StorageSettings(),
                cast(_Tree, before),
                cast(_Tree, after),
                "onboarding",
                code_after=cast(_Tree, SimpleNamespace(members={new_source: "100644"})),
            )
            moved_documents = (
                {old_path: {"doc_type": "file-level-onboarding", "path": old_source}},
                {new_path: {"doc_type": "file-level-onboarding", "path": new_source}},
            )
            census.sidecars(old_source, moved_documents, required=False)
            census.sidecars(new_source, moved_documents, required=False)
            census.edited_documents(moved_documents)
            self.assertEqual(census.blockers, [])
            rows = {row.identity.memoryRootRelativePath: row for row in census.rows.values()}
            self.assertEqual(rows[old_path].expectedFinalPresence, "absent")
            self.assertEqual(rows[new_path].expectedFinalPresence, "present")

    def test_entity_catalog_alignment_rejects_orphaned_fingerprint_before_code_rails(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            onboarding = Path(tmp_dir) / "onboarding"
            write_entity_catalog(
                onboarding / "entities.md",
                inventory=["Present"],
                fingerprints=["Present", "Orphan"],
            )

            result = run_memory_quality_check(
                onboarding, checks=[entity_catalog_alignment.CHECK_NAME]
            )

            self.assertFalse(result["ok"])
            self.assertEqual(result["findingCount"], 1)
            self.assertEqual(result["findings"][0]["code"], "entity_fingerprint_without_inventory")
            self.assertEqual(BEFORE_METADATA_REFRESH_CHECKS[0], entity_catalog_alignment.CHECK_NAME)

    def test_entity_catalog_alignment_accepts_one_fingerprint_per_inventory_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            onboarding = Path(tmp_dir) / "onboarding"
            write_entity_catalog(
                onboarding / "entities.md", inventory=["Aligned"], fingerprints=["Aligned"]
            )

            result = run_memory_quality_check(onboarding)

            self.assertTrue(result["ok"])
            self.assertIn(entity_catalog_alignment.CHECK_NAME, result["checks"])


def initialize_clean_memory_fixture(root: Path) -> None:
    repo = root / "workspace" / "agents-remember"
    memory = root / "ar-coordination" / "memory-repos" / "ar-agents-remember"
    (memory / "system").mkdir(parents=True, exist_ok=True)
    (memory / "onboarding").mkdir(parents=True, exist_ok=True)
    (memory / "system" / "settings.md").write_text("# Settings\n", encoding="utf-8")
    repo.mkdir(parents=True, exist_ok=True)
    run_git(repo, ["init"])
    run_git(repo, ["config", "user.email", "agents-remember@example.invalid"])
    run_git(repo, ["config", "user.name", "Agents Remember"])
    (repo / "README.md").write_text("# Fixture\n", encoding="utf-8")
    run_git(repo, ["add", "README.md"])
    run_git(repo, ["commit", "-m", "init"])
    write_file_level_onboarding(
        memory / "onboarding" / "README.md.md",
        source_path="README.md",
        commit_hash=git_output(repo, ["rev-parse", "HEAD"]),
        commit_date=git_output(repo, ["show", "-s", "--format=%cI", "HEAD"]),
    )


def git_output(repo: Path, args: list[str]) -> str:
    result = subprocess.run(["git", *args], cwd=repo, text=True, capture_output=True, check=False)
    if result.returncode != 0:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout.strip()


def run_git(repo: Path, args: list[str]) -> None:
    result = subprocess.run(["git", *args], cwd=repo, text=True, capture_output=True, check=False)
    if result.returncode != 0:
        raise AssertionError(result.stderr or result.stdout)


if __name__ == "__main__":
    unittest.main()
