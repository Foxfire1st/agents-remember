"""Ratcheting anti-slop architectural rails for the curation and role pipelines.

Enforces structural invariants over ``application/curation_pipeline/`` and
``cli/role_pipeline*`` / ``cli/pipeline/``:

1. AST regex-call ceilings (combined ``re.compile`` + inline ``re.<fn>`` calls):
   ``application/curation_pipeline/backends/`` == 0, ``application/curation_pipeline/`` <= 36
   aggregate (independent of compile/inline composition), and ``cli/role_pipeline*`` +
   ``cli/pipeline/`` <= 9.
2. Zero occurrences of banned prose/think-tag/snapshot/coherence-status slop symbols and
   think-tag substrings repo-wide under ``mcp/src/``.
3. Per-new-file size ceiling (``<= 650`` LOC) for new modules under
   ``application/curation_pipeline/`` and all modules under ``cli/pipeline/``, plus
   ``<= 55`` LOC for ``backends/json_extract.py``.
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

BACKENDS_REGEX_CEILING: Final = 0
CURATION_PIPELINE_TOTAL_CEILING: Final = 36
CLI_ROLE_PIPELINE_TOTAL_CEILING: Final = 9

NEW_FILE_MAX_LOC: Final = 650
JSON_EXTRACT_MAX_LOC: Final = 55

# Pre-existing baseline modules under application/curation_pipeline/ (including moved stage
# files). New modules such as worktree_tx.py remain strictly gated by NEW_FILE_MAX_LOC.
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
        "stage0/prep.py",
        "stage1/card_repair.py",
        "stage1/cards.py",
        "stage2/knowledge.py",
        "stage2/knowledge_validation.py",
        "stage2/relations.py",
        "stage2/relations_validation.py",
        "stage3/coherence.py",
        "stage3/mqc.py",
        "stage3/publish.py",
        "stage3/rejudge.py",
        "stage3/repair_scope.py",
        "stage3/review_repair.py",
    }
)

BANNED_SLOP_SYMBOLS: Final[frozenset[str]] = frozenset(
    {
        "_PROSE_ARROW_LINE_RE",
        "_UNQUOTED_KEY_LINE_RE",
        "_INLINE_THINK_OPEN",
        "_INLINE_THINK_CLOSED",
        "capture_memory_bytes_snapshot",
        "restore_memory_bytes_snapshot",
        "POST_WRITE_COHERENCE_STATUSES",
        "observe_brief_writes",
    }
)

BANNED_SLOP_SUBSTRINGS: Final[tuple[str, ...]] = (
    "<think",
    "</think",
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
    """Check AST regex ceilings across curation_pipeline, backends, and CLI pipeline modules."""

    violations: list[str] = []
    curation_root = src_root / "application" / "curation_pipeline"
    backends_total = 0
    for path in _iter_python_files(curation_root / "backends"):
        comp, inline = _count_regex_calls(path.read_text(encoding="utf-8"))
        backends_total += comp + inline
    if backends_total > BACKENDS_REGEX_CEILING:
        violations.append(
            f"application/curation_pipeline/backends regex count {backends_total} exceeds "
            f"ceiling {BACKENDS_REGEX_CEILING}"
        )

    curation_total = 0
    for path in _iter_python_files(curation_root):
        comp, inline = _count_regex_calls(path.read_text(encoding="utf-8"))
        curation_total += comp + inline
    if curation_total > CURATION_PIPELINE_TOTAL_CEILING:
        violations.append(
            f"application/curation_pipeline total regex count {curation_total} exceeds "
            f"ceiling {CURATION_PIPELINE_TOTAL_CEILING}"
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
    """Check that banned slop symbols and substrings do not exist anywhere under ``src_root``."""

    violations: list[str] = []
    for path in _iter_python_files(src_root):
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(src_root).as_posix()
        for symbol in sorted(_scan_banned_symbols(text)):
            violations.append(f"banned slop symbol {symbol} found in {rel}")
        lowered = text.lower()
        for token in BANNED_SLOP_SUBSTRINGS:
            if token in lowered:
                violations.append(f"banned slop substring {token!r} found in {rel}")
    return violations


def check_new_file_size_ceilings(src_root: Path) -> list[str]:
    """Check <= 650 LOC ceiling on new curation_pipeline/ and cli/pipeline/ modules + json_extract."""

    violations: list[str] = []
    curation_root = src_root / "application" / "curation_pipeline"
    json_extract = curation_root / "backends" / "json_extract.py"
    if json_extract.is_file():
        je_loc = len(json_extract.read_text(encoding="utf-8").splitlines())
        if je_loc > JSON_EXTRACT_MAX_LOC:
            violations.append(
                f"application/curation_pipeline/backends/json_extract.py has {je_loc} LOC "
                f"(ceiling {JSON_EXTRACT_MAX_LOC})"
            )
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

        self._check_synthetic_backends_and_cli_regex_rails()
        self._check_synthetic_curation_aggregate_regex_rails()
        self._check_synthetic_slop_and_size_rails()

    def _check_synthetic_backends_and_cli_regex_rails(self) -> None:
        with self.subTest("synthetic_backends_regex_ceiling_zero"):
            for label, body in (
                ("compiled", "import re\nP = re.compile(r'x')\n"),
                ("inline", "from re import match\nmatch('a', 'a')\n"),
            ):
                with tempfile.TemporaryDirectory() as raw:
                    root = Path(raw)
                    _write_module(root, "application/curation_pipeline/backends/bad.py", body)
                    violations = check_regex_ceilings(root)
                    self.assertTrue(
                        any("backends regex count" in msg for msg in violations),
                        f"{label}: {violations}",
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

    def _check_synthetic_curation_aggregate_regex_rails(self) -> None:
        with self.subTest("synthetic_curation_aggregate_boundary_composition_independent"):
            passing_cases = (
                (
                    "36_compiled_0_inline",
                    "import re\n"
                    + "".join(
                        f"P{i} = re.compile(r'x')\n" for i in range(CURATION_PIPELINE_TOTAL_CEILING)
                    ),
                ),
                (
                    "0_compiled_36_inline",
                    "import re as regex\nfrom re import search\n"
                    + "".join(
                        "regex.match('a', 'a')\n" if i % 2 == 0 else "search('a', 'a')\n"
                        for i in range(CURATION_PIPELINE_TOTAL_CEILING)
                    ),
                ),
                (
                    "35_compiled_1_inline",
                    "import re\n"
                    + "".join(
                        f"P{i} = re.compile(r'x')\n"
                        for i in range(CURATION_PIPELINE_TOTAL_CEILING - 1)
                    )
                    + "re.match('a', 'a')\n",
                ),
            )
            for label, body in passing_cases:
                with tempfile.TemporaryDirectory() as raw:
                    root = Path(raw)
                    _write_module(root, "application/curation_pipeline/at_ceiling.py", body)
                    self.assertEqual(check_regex_ceilings(root), [], label)

            failing_cases = (
                (
                    "36_compiled_1_inline",
                    "import re\n"
                    + "".join(
                        f"P{i} = re.compile(r'x')\n" for i in range(CURATION_PIPELINE_TOTAL_CEILING)
                    )
                    + "re.match('a', 'a')\n",
                ),
                (
                    "0_compiled_37_inline",
                    "import re\n" + "re.search('a', 'a')\n" * (CURATION_PIPELINE_TOTAL_CEILING + 1),
                ),
            )
            for label, body in failing_cases:
                with tempfile.TemporaryDirectory() as raw:
                    root = Path(raw)
                    _write_module(root, "application/curation_pipeline/overflow.py", body)
                    violations = check_regex_ceilings(root)
                    self.assertTrue(
                        any("total regex count 37 exceeds ceiling 36" in msg for msg in violations),
                        f"{label}: {violations}",
                    )

    def _check_synthetic_slop_and_size_rails(self) -> None:
        with self.subTest("synthetic_banned_slop_symbols_and_substrings_caught"):
            for symbol in sorted(BANNED_SLOP_SYMBOLS):
                with tempfile.TemporaryDirectory() as raw:
                    root = Path(raw)
                    _write_module(root, "application/other.py", f"{symbol} = None\n")
                    violations = check_banned_slop_symbols(root)
                    self.assertTrue(
                        any(symbol in msg for msg in violations),
                        f"expected {symbol} violation, got {violations}",
                    )
            for token in BANNED_SLOP_SUBSTRINGS:
                with tempfile.TemporaryDirectory() as raw:
                    root = Path(raw)
                    _write_module(root, "application/other.py", f'X = "{token}>"\n')
                    violations = check_banned_slop_symbols(root)
                    self.assertTrue(
                        any(token in msg for msg in violations),
                        f"expected {token} violation, got {violations}",
                    )

        with (
            self.subTest("synthetic_new_file_and_json_extract_size_ceilings_caught"),
            tempfile.TemporaryDirectory() as raw,
        ):
            root = Path(raw)
            too_long = "x = 1\n" * (NEW_FILE_MAX_LOC + 1)
            _write_module(root, "application/curation_pipeline/batching.py", "x = 1\n" * 659)
            _write_module(root, "application/curation_pipeline/lease.py", too_long)
            self.assertEqual(check_new_file_size_ceilings(root), [])
            _write_module(root, "application/curation_pipeline/brand_new.py", too_long)
            _write_module(root, "cli/pipeline/brand_new.py", too_long)
            _write_module(
                root,
                "application/curation_pipeline/backends/json_extract.py",
                "x = 1\n" * (JSON_EXTRACT_MAX_LOC + 1),
            )
            violations = check_new_file_size_ceilings(root)
            self.assertEqual(len(violations), 3, violations)
            self.assertTrue(
                any("application/curation_pipeline/brand_new.py" in msg for msg in violations)
            )
            self.assertTrue(any("cli/pipeline/brand_new.py" in msg for msg in violations))
            self.assertTrue(any("json_extract.py" in msg for msg in violations))
