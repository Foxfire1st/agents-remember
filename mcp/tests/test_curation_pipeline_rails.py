"""Ratcheting anti-slop architectural rails for the curation and role pipelines.

Enforces three structural invariants over ``application/curation_pipeline/`` and
``cli/role_pipeline*`` / ``cli/pipeline/``:

1. AST regex-call ceilings (both ``re.compile`` and inline ``re.<fn>`` calls),
   initialized at the exact ``554c0da3c680`` baseline so no regression can creep in
   before subsequent leaves ratchet the ceilings down.
2. Zero occurrences of banned prose/think-tag scraping symbols repo-wide.
3. Per-new-file size ceiling (``<= 650`` LOC) for new modules under
   ``application/curation_pipeline/`` (paths absent at the ``554c0da3c680``
   baseline) and all modules under ``cli/pipeline/``. Existing baseline modules
   under ``application/curation_pipeline/`` are outside the new-file size guard.
"""

from __future__ import annotations

import ast
import tempfile
import unittest
from pathlib import Path
from typing import Final

REPOSITORY_ROOT: Final = Path(__file__).resolve().parents[2]
SRC_ROOT: Final = REPOSITORY_ROOT / "mcp" / "src" / "agents_remember"

INLINE_RE_METHODS: Final[frozenset[str]] = frozenset(
    {"match", "search", "sub", "subn", "fullmatch", "findall", "finditer", "split"}
)

# Exact 554c0da3c680 baseline ceilings so regex counts cannot grow before follow-up ratchets.
CURATION_PIPELINE_COMPILE_CEILING: Final = 51
CURATION_PIPELINE_INLINE_CEILING: Final = 3
CLI_ROLE_PIPELINE_TOTAL_CEILING: Final = 9

NEW_FILE_MAX_LOC: Final = 650

# Existing application/curation_pipeline/ paths present at the 554c0da3c680 baseline.
# The <= 650 LOC ceiling applies to new files in application/curation_pipeline/ and
# all files in cli/pipeline/, never to pre-existing baseline modules.
EXISTING_CURATION_PIPELINE_FILES: Final[frozenset[str]] = frozenset(
    {
        "__init__.py",
        "alignments.py",
        "ar_bridge.py",
        "assembler.py",
        "backends/__init__.py",
        "backends/factory.py",
        "backends/host_seat.py",
        "backends/host_seat_scratch.py",
        "backends/host_seat_wait.py",
        "backends/json_extract.py",
        "backends/openai_compat.py",
        "backends/preflight.py",
        "backends/protocol.py",
        "backends/token_gate.py",
        "batching.py",
        "card_editor.py",
        "config.py",
        "lease.py",
        "orchestrator.py",
        "post_mqc_checkpoint.py",
        "prompts.py",
        "stage0_prep.py",
        "stage1_card_repair.py",
        "stage1_cards.py",
        "stage2_knowledge.py",
        "stage2_knowledge_validation.py",
        "stage2_relations.py",
        "stage2_relations_validation.py",
        "stage3_coherence.py",
        "stage3_mqc.py",
        "stage3_publish.py",
        "stage3_rejudge.py",
        "stage3_repair_scope.py",
        "stage3_review_repair.py",
    }
)

BANNED_SLOP_SYMBOLS: Final[frozenset[str]] = frozenset(
    {
        "_PROSE_ARROW_LINE_RE",
        "_UNQUOTED_KEY_LINE_RE",
        "_INLINE_THINK_OPEN",
        "_INLINE_THINK_CLOSED",
    }
)


def _collect_re_bindings(tree: ast.AST) -> tuple[set[str], set[str], set[str]]:
    re_aliases: set[str] = set()
    direct_compile: set[str] = set()
    direct_inline: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "re":
                    re_aliases.add(alias.asname or "re")
        elif isinstance(node, ast.ImportFrom) and node.module == "re" and node.level == 0:
            for alias in node.names:
                local = alias.asname or alias.name
                if alias.name == "compile":
                    direct_compile.add(local)
                elif alias.name in INLINE_RE_METHODS:
                    direct_inline.add(local)
    return re_aliases, direct_compile, direct_inline


def _classify_re_call(
    func: ast.expr,
    re_aliases: set[str],
    direct_compile: set[str],
    direct_inline: set[str],
) -> tuple[int, int]:
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in re_aliases
    ):
        if func.attr == "compile":
            return 1, 0
        if func.attr in INLINE_RE_METHODS:
            return 0, 1
    elif isinstance(func, ast.Name):
        if func.id in direct_compile:
            return 1, 0
        if func.id in direct_inline:
            return 0, 1
    return 0, 0


def _count_regex_calls(source: str) -> tuple[int, int]:
    """Return ``(re_compile_count, inline_re_call_count)`` via AST inspection."""

    tree = ast.parse(source)
    re_aliases, direct_compile, direct_inline = _collect_re_bindings(tree)
    compile_count = 0
    inline_count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            comp, inline = _classify_re_call(node.func, re_aliases, direct_compile, direct_inline)
            compile_count += comp
            inline_count += inline
    return compile_count, inline_count


def _scan_banned_symbols(source: str) -> set[str]:
    """Return every banned symbol name defined, imported, or referenced in ``source``."""

    tree = ast.parse(source)
    found: set[str] = set()
    for node in ast.walk(tree):
        names: tuple[str | None, ...] = ()
        if isinstance(node, ast.Name):
            names = (node.id,)
        elif isinstance(node, ast.Attribute):
            names = (node.attr,)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = (node.name,)
        elif isinstance(node, ast.alias):
            names = (node.name, node.asname)
        for name in names:
            if name in BANNED_SLOP_SYMBOLS:
                found.add(name)
    return found


def _iter_python_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return sorted(path for path in root.rglob("*.py") if path.is_file())


def _iter_cli_pipeline_files(src_root: Path) -> list[Path]:
    cli_root = src_root / "cli"
    if not cli_root.exists():
        return []
    files = list(cli_root.glob("role_pipeline*.py"))
    files.extend(_iter_python_files(cli_root / "pipeline"))
    return sorted(set(files))


def check_regex_ceilings(src_root: Path) -> list[str]:
    """Check AST regex ceilings across curation_pipeline and CLI pipeline modules."""

    violations: list[str] = []
    curation_compile = 0
    curation_inline = 0
    for path in _iter_python_files(src_root / "application" / "curation_pipeline"):
        comp, inline = _count_regex_calls(path.read_text(encoding="utf-8"))
        curation_compile += comp
        curation_inline += inline
    if curation_compile > CURATION_PIPELINE_COMPILE_CEILING:
        violations.append(
            f"application/curation_pipeline re.compile count {curation_compile} exceeds "
            f"ceiling {CURATION_PIPELINE_COMPILE_CEILING}"
        )
    if curation_inline > CURATION_PIPELINE_INLINE_CEILING:
        violations.append(
            f"application/curation_pipeline inline re.<fn> count {curation_inline} exceeds "
            f"ceiling {CURATION_PIPELINE_INLINE_CEILING}"
        )

    cli_total = 0
    for path in _iter_cli_pipeline_files(src_root):
        comp, inline = _count_regex_calls(path.read_text(encoding="utf-8"))
        cli_total += comp + inline
    if cli_total > CLI_ROLE_PIPELINE_TOTAL_CEILING:
        violations.append(
            f"cli/role_pipeline* + cli/pipeline regex count {cli_total} exceeds "
            f"ceiling {CLI_ROLE_PIPELINE_TOTAL_CEILING}"
        )
    return violations


def check_banned_slop_symbols(src_root: Path) -> list[str]:
    """Check that banned slop symbols do not exist anywhere under ``src_root``."""

    violations: list[str] = []
    for path in _iter_python_files(src_root):
        found = _scan_banned_symbols(path.read_text(encoding="utf-8"))
        for symbol in sorted(found):
            rel = path.relative_to(src_root).as_posix()
            violations.append(f"banned slop symbol {symbol} found in {rel}")
    return violations


def check_new_file_size_ceilings(src_root: Path) -> list[str]:
    """Check <= 650 LOC ceiling on new curation_pipeline/ and cli/pipeline/ modules."""

    violations: list[str] = []
    curation_root = src_root / "application" / "curation_pipeline"
    for path in _iter_python_files(curation_root):
        rel = path.relative_to(curation_root).as_posix()
        if rel in EXISTING_CURATION_PIPELINE_FILES:
            continue
        loc = len(path.read_text(encoding="utf-8").splitlines())
        if loc > NEW_FILE_MAX_LOC:
            violations.append(
                f"application/curation_pipeline/{rel} has {loc} LOC "
                f"(new-file ceiling {NEW_FILE_MAX_LOC})"
            )
    cli_pipeline_root = src_root / "cli" / "pipeline"
    for path in _iter_python_files(cli_pipeline_root):
        rel = path.relative_to(cli_pipeline_root).as_posix()
        loc = len(path.read_text(encoding="utf-8").splitlines())
        if loc > NEW_FILE_MAX_LOC:
            violations.append(
                f"cli/pipeline/{rel} has {loc} LOC (new-file ceiling {NEW_FILE_MAX_LOC})"
            )
    return violations


def check_all_rails(src_root: Path) -> list[str]:
    """Run every curation-pipeline architectural rail over ``src_root``."""

    return [
        *check_regex_ceilings(src_root),
        *check_banned_slop_symbols(src_root),
        *check_new_file_size_ceilings(src_root),
    ]


def _write_module(root: Path, rel: str, content: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


class CurationPipelineRailsTests(unittest.TestCase):
    """Verify live repository compliance and synthetic violation detection for all rails."""

    def test_curation_pipeline_rails_and_synthetic_violations(self) -> None:
        with self.subTest("live_repository_passes_all_rails"):
            self.assertEqual(check_all_rails(SRC_ROOT), [])

        with (
            self.subTest("synthetic_clean_tree_passes"),
            tempfile.TemporaryDirectory() as raw,
        ):
            root = Path(raw)
            _write_module(root, "application/curation_pipeline/clean.py", "X = 1\n")
            _write_module(root, "cli/pipeline/clean.py", "Y = 2\n")
            self.assertEqual(check_all_rails(root), [])

        with (
            self.subTest("synthetic_curation_compile_ceiling_exceeded"),
            tempfile.TemporaryDirectory() as raw,
        ):
            root = Path(raw)
            body = "import re\n" + "".join(
                f"P{i} = re.compile(r'x')\n" for i in range(CURATION_PIPELINE_COMPILE_CEILING + 1)
            )
            _write_module(root, "application/curation_pipeline/overflow.py", body)
            violations = check_regex_ceilings(root)
            self.assertTrue(
                any("re.compile count" in msg for msg in violations),
                violations,
            )

        with (
            self.subTest("synthetic_curation_inline_ceiling_exceeded"),
            tempfile.TemporaryDirectory() as raw,
        ):
            root = Path(raw)
            body = (
                "import re as regex\n"
                "from re import search\n"
                "regex.match('a', 'a')\n"
                "regex.sub('a', 'b', 'a')\n"
                "regex.findall('a', 'a')\n"
                "search('a', 'a')\n"
            )
            _write_module(root, "application/curation_pipeline/inline_overflow.py", body)
            violations = check_regex_ceilings(root)
            self.assertTrue(
                any("inline re.<fn> count" in msg for msg in violations),
                violations,
            )

        with (
            self.subTest("synthetic_cli_regex_ceiling_exceeded"),
            tempfile.TemporaryDirectory() as raw,
        ):
            root = Path(raw)
            body = "from re import compile as rc\n" + "".join(
                f"P{i} = rc(r'x')\n" for i in range(CLI_ROLE_PIPELINE_TOTAL_CEILING + 1)
            )
            _write_module(root, "cli/pipeline/overflow.py", body)
            violations = check_regex_ceilings(root)
            self.assertTrue(
                any("cli/role_pipeline* + cli/pipeline regex count" in msg for msg in violations),
                violations,
            )

        with self.subTest("synthetic_banned_slop_symbols_caught"):
            for symbol in sorted(BANNED_SLOP_SYMBOLS):
                with tempfile.TemporaryDirectory() as raw:
                    root = Path(raw)
                    _write_module(root, "application/other.py", f"{symbol} = None\n")
                    violations = check_banned_slop_symbols(root)
                    self.assertTrue(
                        any(symbol in msg for msg in violations),
                        f"expected {symbol} violation, got {violations}",
                    )

        with (
            self.subTest("synthetic_new_file_size_ceilings_caught_and_existing_exempt"),
            tempfile.TemporaryDirectory() as raw,
        ):
            root = Path(raw)
            too_long = "x = 1\n" * (NEW_FILE_MAX_LOC + 1)
            # Pre-existing baseline modules (both large and smaller) are NOT gated by the new-file rule.
            _write_module(root, "application/curation_pipeline/batching.py", "x = 1\n" * 659)
            _write_module(root, "application/curation_pipeline/lease.py", too_long)
            self.assertEqual(check_new_file_size_ceilings(root), [])
            # Brand-new modules in either root exceeding 650 LOC are rejected.
            _write_module(root, "application/curation_pipeline/brand_new.py", too_long)
            _write_module(root, "cli/pipeline/brand_new.py", too_long)
            violations = check_new_file_size_ceilings(root)
            self.assertEqual(len(violations), 2, violations)
            self.assertTrue(
                any("application/curation_pipeline/brand_new.py" in msg for msg in violations)
            )
            self.assertTrue(any("cli/pipeline/brand_new.py" in msg for msg in violations))
