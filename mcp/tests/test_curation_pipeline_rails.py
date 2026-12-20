"""Ratcheting anti-slop architectural rails for the curation and role pipelines.

Enforces structural invariants over ``application/curation_pipeline/`` and
``cli/role_pipeline*`` / ``cli/pipeline/``:

1. AST regex-call ceilings (combined ``re.compile`` + inline ``re.<fn>`` calls):
   ``backends/`` == 0, ``repair/`` == 0, ``stage1/`` == 0,
   ``application/curation_pipeline/`` <= 12 aggregate, and
   ``cli/role_pipeline*`` + ``cli/pipeline/`` <= 9.
2. Zero occurrences of banned prose/think-tag/snapshot/coherence-status slop symbols and
   think-tag substrings repo-wide under ``mcp/src/``.
3. File modularity ceilings:
   ``repair/scoped_repair.py`` <= 450, ``backends/json_extract.py`` <= 55, and
   <= 650 LOC for every file under ``application/curation_pipeline/`` (except untouched
   ``batching.py`` and ``backends/host_seat.py``) and ``cli/pipeline/``.
4. Prohibited regex-use guard: zero regex calls in prompt/draft/stage/repair/backend modules
   and zero regexes applied over prose, verdicts, error strings, diffs, or model output, even
   below the aggregate numeric ceiling.
5. Deleted legacy modules stay deleted and subpackage ``__init__.py`` files stay docstring-only
   (zero compatibility re-export shims).
6. Stage modules (``stage0/``..``stage3/``) perform zero direct filesystem writes (covering
   ``Path.open`` and built-in ``open`` write modes); all mutations route through the
   transactional write boundary (``apply.py``, ``ar_bridge.py``, ``worktree_tx.py``).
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
REPAIR_REGEX_CEILING: Final = 0
STAGE1_REGEX_CEILING: Final = 0
CURATION_PIPELINE_TOTAL_CEILING: Final = 12
CLI_ROLE_PIPELINE_TOTAL_CEILING: Final = 9

NEW_FILE_MAX_LOC: Final = 650
SCOPED_REPAIR_MAX_LOC: Final = 450
JSON_EXTRACT_MAX_LOC: Final = 55

# Only untouched baseline modules exceeding 650 LOC are exempt from NEW_FILE_MAX_LOC.
EXEMPT_OVER_650_CURATION_FILES: Final[frozenset[str]] = frozenset(
    {
        "batching.py",
        "backends/host_seat.py",
    }
)

DELETED_LEGACY_MODULES: Final[tuple[str, ...]] = (
    "card_editor.py",
    "stage1/card_repair.py",
    "alignments.py",
    "assembler.py",
    "stage2/knowledge_validation.py",
    "stage2/relations_validation.py",
    "stage3/repair_scope.py",
    "stage3/review_repair.py",
)

DOCSTRING_ONLY_INITS: Final[tuple[str, ...]] = (
    "stage0/__init__.py",
    "stage1/__init__.py",
    "stage2/__init__.py",
    "stage3/__init__.py",
    "repair/__init__.py",
)

STAGE_SUBPACKAGES: Final[tuple[str, ...]] = ("stage0", "stage1", "stage2", "stage3")

PROHIBITED_REGEX_SUBPACKAGES: Final[frozenset[str]] = frozenset(
    {"backends", "repair", "stage1", "stage2", "stage3"}
)
PROHIBITED_REGEX_MODULES: Final[frozenset[str]] = frozenset(
    {
        "apply.py",
        "draft.py",
        "orchestrator.py",
        "post_mqc_checkpoint.py",
        "prompts.py",
        "publisher.py",
        "scratch_routes.py",
        "worktree_tx.py",
    }
)
FORBIDDEN_REGEX_DOMAIN_TOKENS: Final[tuple[str, ...]] = (
    "prose",
    "verdict",
    "error",
    "refusal",
    "diff",
    "prompt",
    "model",
    "reply",
    "output",
    "response",
    "draft",
    "rationale",
    "summary",
    "markdown",
    "card",
    "note",
    "body",
    "finding",
    "reason",
    "statement",
    "description",
    "handoff",
    "problem",
    "retry",
)

FORBIDDEN_STAGE_WRITE_METHODS: Final[frozenset[str]] = frozenset(
    {"write_text", "write_bytes", "unlink"}
)
FORBIDDEN_STAGE_WRITE_CALLS: Final[frozenset[str]] = frozenset(
    {
        "atomic_write_text",
        "atomic_write_bytes",
        "replace",
        "remove",
        "copy",
        "copy2",
        "copyfile",
        "move",
        "rmtree",
    }
)
WRITE_OPEN_MODES: Final[frozenset[str]] = frozenset({"w", "a", "x", "+"})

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


def _subpackage_regex_total(root: Path) -> int:
    total = 0
    for path in _iter_python_files(root):
        comp, inline = _count_regex_calls(path.read_text(encoding="utf-8"))
        total += comp + inline
    return total


def check_regex_ceilings(src_root: Path) -> list[str]:
    """Check AST regex ceilings across curation_pipeline, subpackages, and CLI pipeline modules."""

    violations: list[str] = []
    curation_root = src_root / "application" / "curation_pipeline"
    subpkg_rails = (
        ("backends", BACKENDS_REGEX_CEILING),
        ("repair", REPAIR_REGEX_CEILING),
        ("stage1", STAGE1_REGEX_CEILING),
    )
    for subpkg, ceiling in subpkg_rails:
        count = _subpackage_regex_total(curation_root / subpkg)
        if count > ceiling:
            violations.append(
                f"application/curation_pipeline/{subpkg} regex count {count} exceeds "
                f"ceiling {ceiling}"
            )

    curation_total = _subpackage_regex_total(curation_root)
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
    """Check scoped_repair/json_extract caps and <= 650 LOC file ceiling."""

    violations: list[str] = []
    curation_root = src_root / "application" / "curation_pipeline"
    special_caps = (
        ("backends/json_extract.py", JSON_EXTRACT_MAX_LOC),
        ("repair/scoped_repair.py", SCOPED_REPAIR_MAX_LOC),
    )
    for rel, cap in special_caps:
        target = curation_root / rel
        if target.is_file():
            loc = len(target.read_text(encoding="utf-8").splitlines())
            if loc > cap:
                violations.append(
                    f"application/curation_pipeline/{rel} has {loc} LOC (ceiling {cap})"
                )

    for path in _iter_python_files(curation_root):
        rel = path.relative_to(curation_root).as_posix()
        loc = len(path.read_text(encoding="utf-8").splitlines())
        if rel in EXEMPT_OVER_650_CURATION_FILES:
            continue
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


def check_deleted_legacy_and_shims(src_root: Path) -> list[str]:
    """Verify deleted legacy modules stay absent and subpackage __init__.py files stay docstring-only."""

    violations: list[str] = []
    curation_root = src_root / "application" / "curation_pipeline"
    for rel in DELETED_LEGACY_MODULES:
        if (curation_root / rel).exists():
            violations.append(
                f"deleted legacy module reappeared: application/curation_pipeline/{rel}"
            )
    for rel in DOCSTRING_ONLY_INITS:
        target = curation_root / rel
        if not target.is_file():
            continue
        tree = ast.parse(target.read_text(encoding="utf-8"))
        for stmt in tree.body:
            is_doc = (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            )
            if not is_doc:
                violations.append(
                    f"subpackage init must be docstring-only (no compatibility shims): "
                    f"application/curation_pipeline/{rel}"
                )
                break
    return violations


def _compiled_regex_names(
    tree: ast.AST, re_aliases: set[str], direct_compile: set[str]
) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            if _classify_re_call(node.value.func, re_aliases, direct_compile, set())[0]:
                names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and isinstance(node.value, ast.Call)
            and _classify_re_call(node.value.func, re_aliases, direct_compile, set())[0]
        ):
            names.add(node.target.id)
    return names


def _regex_calls_in_node(
    node: ast.AST,
    re_aliases: set[str],
    direct_compile: set[str],
    direct_inline: set[str],
    compiled_names: set[str],
) -> list[ast.Call]:
    calls: list[ast.Call] = []
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        comp, inline = _classify_re_call(sub.func, re_aliases, direct_compile, direct_inline)
        if (
            comp
            or inline
            or (
                isinstance(sub.func, ast.Attribute)
                and isinstance(sub.func.value, ast.Name)
                and sub.func.value.id in compiled_names
                and sub.func.attr in INLINE_RE_METHODS
            )
        ):
            calls.append(sub)
    return calls


def _call_input_tokens(call: ast.Call) -> list[str]:
    tokens: list[str] = []
    for arg in (*call.args, *(kw.value for kw in call.keywords)):
        for sub in ast.walk(arg):
            if isinstance(sub, ast.Name):
                tokens.append(sub.id)
            elif isinstance(sub, ast.Attribute):
                tokens.append(sub.attr)
            elif isinstance(sub, ast.Subscript):
                sl = sub.slice
                if isinstance(sl, ast.Constant) and isinstance(sl.value, str):
                    tokens.append(sl.value)
            elif (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "get"
                and sub.args
                and isinstance(sub.args[0], ast.Constant)
                and isinstance(sub.args[0].value, str)
            ):
                tokens.append(sub.args[0].value)
    return tokens


def _domain_match(ident: str) -> str | None:
    low = ident.lower()
    for tok in FORBIDDEN_REGEX_DOMAIN_TOKENS:
        if tok in low:
            return tok
    return None


def check_prohibited_regex_uses(src_root: Path) -> list[str]:
    """Catch prohibited regex modules and regexes over prose/verdicts/errors/diffs/model output."""

    violations: list[str] = []
    curation_root = src_root / "application" / "curation_pipeline"
    for path in _iter_python_files(curation_root):
        rel = path.relative_to(curation_root).as_posix()
        source = path.read_text(encoding="utf-8")
        comp, inline = _count_regex_calls(source)
        if comp + inline == 0:
            continue
        top = rel.split("/", 1)[0]
        if rel in PROHIBITED_REGEX_MODULES or top in PROHIBITED_REGEX_SUBPACKAGES:
            violations.append(
                f"prohibited regex use in application/curation_pipeline/{rel} ({comp + inline} call(s))"
            )
            continue
        tree = ast.parse(source)
        re_aliases, direct_compile, direct_inline = _collect_re_bindings(tree)
        compiled_names = _compiled_regex_names(tree, re_aliases, direct_compile)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            rcalls = _regex_calls_in_node(
                node, re_aliases, direct_compile, direct_inline, compiled_names
            )
            if not rcalls:
                continue
            idents = [
                node.name,
                *(a.arg for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)),
                *(tok for rc in rcalls for tok in _call_input_tokens(rc)),
            ]
            if hits := sorted({tok for ident in idents if (tok := _domain_match(ident))}):
                violations.append(
                    f"prohibited regex over {hits} in application/curation_pipeline/{rel}:"
                    f"{node.lineno} ({node.name})"
                )
    return violations


def _is_write_open_call(node: ast.Call) -> bool:
    mode_idx: int | None = None
    if isinstance(node.func, ast.Name) and node.func.id == "open":
        mode_idx = 1
    elif isinstance(node.func, ast.Attribute) and node.func.attr == "open":
        mode_idx = 0
    if mode_idx is None:
        return False
    mode_node: ast.expr | None = node.args[mode_idx] if len(node.args) > mode_idx else None
    for kw in node.keywords:
        if kw.arg == "mode":
            mode_node = kw.value
            break
    if isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str):
        return any(ch in mode_node.value for ch in WRITE_OPEN_MODES)
    return False


def check_no_direct_stage_writes(src_root: Path) -> list[str]:
    """Verify stage0..stage3 modules perform no direct filesystem writes."""

    violations: list[str] = []
    curation_root = src_root / "application" / "curation_pipeline"
    for subpkg in STAGE_SUBPACKAGES:
        for path in _iter_python_files(curation_root / subpkg):
            rel = path.relative_to(curation_root).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if isinstance(node.func, ast.Attribute):
                    if node.func.attr in FORBIDDEN_STAGE_WRITE_METHODS:
                        violations.append(
                            f"direct stage file write .{node.func.attr}() in {rel}:{node.lineno}"
                        )
                    elif (
                        isinstance(node.func.value, ast.Name)
                        and node.func.value.id in {"os", "shutil"}
                        and node.func.attr in FORBIDDEN_STAGE_WRITE_CALLS
                    ):
                        violations.append(
                            f"direct stage file write {node.func.value.id}.{node.func.attr}() "
                            f"in {rel}:{node.lineno}"
                        )
                elif isinstance(node.func, ast.Name) and node.func.id in {
                    "atomic_write_text",
                    "atomic_write_bytes",
                }:
                    violations.append(
                        f"direct stage file write {node.func.id}() in {rel}:{node.lineno}"
                    )
                if _is_write_open_call(node):
                    violations.append(
                        f"direct stage file write open(..., write mode) in {rel}:{node.lineno}"
                    )
    return violations


def check_all_rails(src_root: Path) -> list[str]:
    """Run every curation-pipeline architectural rail over ``src_root``."""

    return [
        *check_regex_ceilings(src_root),
        *check_prohibited_regex_uses(src_root),
        *check_banned_slop_symbols(src_root),
        *check_new_file_size_ceilings(src_root),
        *check_deleted_legacy_and_shims(src_root),
        *check_no_direct_stage_writes(src_root),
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
            _write_module(root, "application/curation_pipeline/stage1/__init__.py", '"""S1."""\n')
            _write_module(root, "cli/pipeline/clean.py", "Y = 2\n")
            self.assertEqual(check_all_rails(root), [])

        self._check_synthetic_subpackage_and_cli_regex_rails()
        self._check_synthetic_curation_aggregate_regex_rails()
        self._check_synthetic_slop_and_size_rails()
        self._check_synthetic_legacy_shim_and_stage_write_rails()

    def _check_synthetic_subpackage_and_cli_regex_rails(self) -> None:
        with self.subTest("synthetic_zero_regex_subpackages"):
            for subpkg in ("backends", "repair", "stage1"):
                for label, body in (
                    ("compiled", "import re\nP = re.compile(r'x')\n"),
                    ("inline", "from re import match\nmatch('a', 'a')\n"),
                ):
                    with tempfile.TemporaryDirectory() as raw:
                        root = Path(raw)
                        _write_module(root, f"application/curation_pipeline/{subpkg}/bad.py", body)
                        violations = check_regex_ceilings(root)
                        self.assertTrue(
                            any(f"/{subpkg} regex count" in msg for msg in violations),
                            f"{subpkg}/{label}: {violations}",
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
                    "12_compiled_0_inline",
                    "import re\n"
                    + "".join(
                        f"P{i} = re.compile(r'x')\n" for i in range(CURATION_PIPELINE_TOTAL_CEILING)
                    ),
                ),
                (
                    "0_compiled_12_inline",
                    "import re as regex\nfrom re import search\n"
                    + "".join(
                        "regex.match('a', 'a')\n" if i % 2 == 0 else "search('a', 'a')\n"
                        for i in range(CURATION_PIPELINE_TOTAL_CEILING)
                    ),
                ),
                (
                    "11_compiled_1_inline",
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
                    "12_compiled_1_inline",
                    "import re\n"
                    + "".join(
                        f"P{i} = re.compile(r'x')\n" for i in range(CURATION_PIPELINE_TOTAL_CEILING)
                    )
                    + "re.match('a', 'a')\n",
                ),
                (
                    "0_compiled_13_inline",
                    "import re\n" + "re.search('a', 'a')\n" * (CURATION_PIPELINE_TOTAL_CEILING + 1),
                ),
            )
            for label, body in failing_cases:
                with tempfile.TemporaryDirectory() as raw:
                    root = Path(raw)
                    _write_module(root, "application/curation_pipeline/overflow.py", body)
                    violations = check_regex_ceilings(root)
                    self.assertTrue(
                        any(
                            f"total regex count {CURATION_PIPELINE_TOTAL_CEILING + 1} "
                            f"exceeds ceiling {CURATION_PIPELINE_TOTAL_CEILING}" in msg
                            for msg in violations
                        ),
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
            self.subTest("synthetic_file_and_package_size_ceilings_caught"),
            tempfile.TemporaryDirectory() as raw,
        ):
            root = Path(raw)
            too_long = "x = 1\n" * (NEW_FILE_MAX_LOC + 1)
            _write_module(root, "application/curation_pipeline/batching.py", "x = 1\n" * 659)
            _write_module(root, "application/curation_pipeline/backends/host_seat.py", too_long)
            self.assertEqual(check_new_file_size_ceilings(root), [])
            _write_module(root, "application/curation_pipeline/brand_new.py", too_long)
            _write_module(root, "cli/pipeline/brand_new.py", too_long)
            _write_module(
                root,
                "application/curation_pipeline/backends/json_extract.py",
                "x = 1\n" * (JSON_EXTRACT_MAX_LOC + 1),
            )
            _write_module(
                root,
                "application/curation_pipeline/repair/scoped_repair.py",
                "x = 1\n" * (SCOPED_REPAIR_MAX_LOC + 1),
            )
            violations = check_new_file_size_ceilings(root)
            self.assertEqual(len(violations), 4, violations)
            self.assertTrue(any("brand_new.py" in msg for msg in violations))
            self.assertTrue(any("cli/pipeline/brand_new.py" in msg for msg in violations))
            self.assertTrue(any("json_extract.py" in msg for msg in violations))
            self.assertTrue(any("scoped_repair.py" in msg for msg in violations))

    def _check_synthetic_legacy_shim_and_stage_write_rails(self) -> None:
        with (
            self.subTest("synthetic_deleted_legacy_module_caught"),
            tempfile.TemporaryDirectory() as raw,
        ):
            root = Path(raw)
            _write_module(root, "application/curation_pipeline/card_editor.py", "X = 1\n")
            violations = check_deleted_legacy_and_shims(root)
            self.assertTrue(any("card_editor.py" in msg for msg in violations), violations)

        with (
            self.subTest("synthetic_subpackage_init_shim_caught"),
            tempfile.TemporaryDirectory() as raw,
        ):
            root = Path(raw)
            _write_module(
                root,
                "application/curation_pipeline/stage2/__init__.py",
                "from .dtos import StoredId\n",
            )
            violations = check_deleted_legacy_and_shims(root)
            self.assertTrue(any("docstring-only" in msg for msg in violations), violations)

        with self.subTest("synthetic_prohibited_regex_use_below_ceiling_caught"):
            for label, rel, code in (
                (
                    "prompts_scrub",
                    "application/curation_pipeline/prompts.py",
                    "import re\nP = re.compile(r'/tmp/\\S+')\n",
                ),
                (
                    "stage2_regex",
                    "application/curation_pipeline/stage2/bad.py",
                    "import re\nre.search(r'x', 'x')\n",
                ),
                (
                    "stage3_regex",
                    "application/curation_pipeline/stage3/bad.py",
                    "import re\nre.sub(r'x', '', 'x')\n",
                ),
                (
                    "prose_verdict_func",
                    "application/curation_pipeline/stage0/extra.py",
                    "import re\nP = re.compile(r'MF-\\d+')\ndef parse_verdict(verdict_text: str):\n    return P.findall(verdict_text)\n",
                ),
                (
                    "error_diff_func",
                    "application/curation_pipeline/helper.py",
                    "import re\ndef clean(error_msg: str, diff_text: str):\n    return re.sub(r'a', 'b', error_msg + diff_text)\n",
                ),
                (
                    "neutral_subscript_error_batching",
                    "application/curation_pipeline/batching.py",
                    "import re\ndef clean(item):\n    return re.sub('x', '', item['error'])\n",
                ),
            ):
                with tempfile.TemporaryDirectory() as raw:
                    root = Path(raw)
                    _write_module(root, rel, code)
                    self.assertEqual(
                        check_regex_ceilings(root), [], f"{label} should be below ceiling"
                    )
                    violations = check_prohibited_regex_uses(root)
                    self.assertTrue(violations, f"expected prohibited regex violation for {label}")

        with self.subTest("synthetic_direct_stage_write_caught"):
            for label, code in (
                ("write_text", "from pathlib import Path\nPath('a').write_text('x')\n"),
                ("atomic", "atomic_write_text('a', 'x')\n"),
                ("open_w", "open('a', 'w')\n"),
                ("open_kw_a", "open('a', mode='a')\n"),
                ("path_open_w", "from pathlib import Path\nPath('a').open('w')\n"),
                ("var_open_a", "p.open('a+')\n"),
                ("path_open_kw_w", "from pathlib import Path\nPath('a').open(mode='w')\n"),
                ("os_replace", "import os\nos.replace('a', 'b')\n"),
            ):
                with tempfile.TemporaryDirectory() as raw:
                    root = Path(raw)
                    _write_module(root, "application/curation_pipeline/stage1/bad.py", code)
                    violations = check_no_direct_stage_writes(root)
                    self.assertTrue(violations, f"expected stage write violation for {label}")
            for label, code in (
                ("open_r", "open('a', 'r')\n"),
                ("path_open_r", "from pathlib import Path\nPath('a').open('r')\n"),
                ("path_open_default", "from pathlib import Path\nPath('a').open()\n"),
            ):
                with tempfile.TemporaryDirectory() as raw:
                    root = Path(raw)
                    _write_module(root, "application/curation_pipeline/stage1/ok.py", code)
                    self.assertEqual(check_no_direct_stage_writes(root), [], label)
