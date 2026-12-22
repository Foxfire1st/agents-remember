"""Ratcheting anti-slop architectural rails for the curation and role pipelines.

Enforces AST regex ceilings, banned slop symbols, file size ceilings (<= 650 LOC), prohibited
regex domains, legacy module absence / docstring-only inits, zero direct stage0..stage3 writes,
and single-writer receipt ownership (including branch-aware shared cli/ receipt caller checks).
"""

from __future__ import annotations

import ast
import tempfile
import unittest
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

REPOSITORY_ROOT: Final = Path(__file__).resolve().parents[2]
SRC_ROOT: Final = REPOSITORY_ROOT / "mcp" / "src" / "agents_remember"
_CP: Final = "application/curation_pipeline"


def _words(raw: str) -> tuple[str, ...]:
    return tuple(raw.split())


def _wset(raw: str) -> frozenset[str]:
    return frozenset(raw.split())


INLINE_RE_METHODS: Final = _wset("match search sub subn fullmatch findall finditer split")
BACKENDS_REGEX_CEILING: Final = 0
REPAIR_REGEX_CEILING: Final = 0
STAGE1_REGEX_CEILING: Final = 0
CURATION_PIPELINE_TOTAL_CEILING: Final = 12
CLI_ROLE_PIPELINE_TOTAL_CEILING: Final = 2
CLI_ZERO_REGEX_MODULES: Final = _words(
    "cli/pipeline/intake.py cli/pipeline/memory_pass.py cli/pipeline/repair.py"
)
CLI_SEAT_STORE_MODULE: Final = "cli/pipeline/seat_store.py"
CLI_PIPELINE_INIT: Final = "cli/pipeline/__init__.py"
CLI_RECEIPT_FILES_MODULE: Final = "cli/role_receipt_files.py"
CLI_SHARED_RECEIPT_CALLERS: Final = _words(
    "cli/paseo_role_tools.py cli/role_held_messages.py cli/role_retirement_receipt.py "
    "cli/role_held_store.py cli/role_launch_archive.py cli/role_held_reconcile.py"
)
RECEIPT_LOCK_LABEL: Final = "role execution receipt"
NEW_FILE_MAX_LOC: Final = 650
SCOPED_REPAIR_MAX_LOC: Final = 450
JSON_EXTRACT_MAX_LOC: Final = 55
# Only untouched baseline modules exceeding 650 LOC are exempt from NEW_FILE_MAX_LOC.
EXEMPT_OVER_650_CURATION_FILES: Final = _wset("batching.py backends/host_seat.py")
DELETED_LEGACY_MODULES: Final = _words(
    "card_editor.py stage1/card_repair.py alignments.py assembler.py "
    "stage2/knowledge_validation.py stage2/relations_validation.py "
    "stage3/repair_scope.py stage3/review_repair.py"
)
DELETED_CLI_LEGACY_MODULES: Final = _words(
    "cli/curate_execution.py cli/role_pipeline_chat.py cli/role_pipeline_delivery_state.py "
    "cli/role_pipeline_dispatch.py cli/role_pipeline_intake.py cli/role_pipeline_journal.py "
    "cli/role_pipeline_notifications.py cli/role_pipeline_recovery_index.py "
    "cli/role_pipeline_repair.py cli/role_pipeline_seat.py"
)
DOCSTRING_ONLY_INITS: Final = _words(
    "stage0/__init__.py stage1/__init__.py stage2/__init__.py stage3/__init__.py repair/__init__.py"
)
STAGE_SUBPACKAGES: Final = ("stage0", "stage1", "stage2", "stage3")
PROHIBITED_REGEX_SUBPACKAGES: Final = _wset("backends repair stage1 stage2 stage3")
PROHIBITED_REGEX_MODULES: Final = _wset(
    "apply.py draft.py orchestrator.py post_mqc_checkpoint.py "
    "prompts.py publisher.py scratch_routes.py worktree_tx.py"
)
FORBIDDEN_REGEX_DOMAIN_TOKENS: Final = _words(
    "prose verdict error refusal diff prompt model reply output response draft rationale "
    "summary markdown card note body finding reason statement description handoff problem retry"
)
PROHIBITED_CLI_REGEX_MODULES: Final = _wset("intake.py memory_pass.py repair.py")
PROHIBITED_CLI_VERDICT_REGEX_SYMBOLS: Final = _wset(
    "verdict_file_declares_pass _TABLE_VERDICT_RE _LINE_VERDICT_RE _VERDICT_HEADING_RE "
    "_BARE_VERDICT_VALUE_RE _PRODUCER_CHECK_RE _PRODUCER_AFFIRM_RE _PRODUCER_NEGATION_RE "
    "_ROUND_SECTION_HEADING_RE"
)
PROHIBITED_CLI_VERDICT_PATTERN_TOKENS: Final = (
    *_words("recommendation verdict pass-with-notes handoff-check producer |block block| block)"),
    "pass with notes",
    "curator\\s+handoff",
    "\\bround\\s+\\d",
)
FORBIDDEN_RECEIPT_WRITE_FUNCS: Final = _wset(
    "_write_receipt write_role_execution_receipt _replace_receipt_bytes"
)
RECEIPT_PATH_WRITE_METHODS: Final = _wset("write_text write_bytes")
RECEIPT_ATOMIC_WRITE_FUNCS: Final = _wset("atomic_write_text atomic_write_bytes")
RECEIPT_REPLACE_FUNCS: Final = _wset("replace atomic_replace")
FORBIDDEN_STAGE_WRITE_METHODS: Final = _wset("write_text write_bytes unlink")
FORBIDDEN_STAGE_WRITE_CALLS: Final = _wset(
    "atomic_write_text atomic_write_bytes replace remove copy copy2 copyfile move rmtree"
)
WRITE_OPEN_MODES: Final = _wset("w a x +")
BANNED_SLOP_SYMBOLS: Final = _wset(
    "_PROSE_ARROW_LINE_RE _UNQUOTED_KEY_LINE_RE _INLINE_THINK_OPEN _INLINE_THINK_CLOSED "
    "capture_memory_bytes_snapshot restore_memory_bytes_snapshot "
    "POST_WRITE_COHERENCE_STATUSES observe_brief_writes"
)
BANNED_SLOP_SUBSTRINGS: Final = ("<think", "</think")


def _has_re_import(tree: ast.AST) -> bool:
    return any(
        (isinstance(n, ast.Import) and any(a.name == "re" for a in n.names))
        or (isinstance(n, ast.ImportFrom) and n.level == 0 and n.module == "re")
        for n in ast.walk(tree)
    )


def _collect_re_bindings(tree: ast.AST) -> tuple[set[str], set[str], set[str]]:
    aliases, comp, inline = set[str](), set[str](), set[str]()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            aliases.update(a.asname or "re" for a in n.names if a.name == "re")
        elif isinstance(n, ast.ImportFrom) and n.module == "re" and n.level == 0:
            for a in n.names:
                loc = a.asname or a.name
                if a.name == "compile":
                    comp.add(loc)
                elif a.name in INLINE_RE_METHODS:
                    inline.add(loc)
    return aliases, comp, inline


def _classify_re_call(
    fn: ast.expr, aliases: set[str], comp: set[str], inline: set[str]
) -> tuple[int, int]:
    if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) and fn.value.id in aliases:
        return (
            (1, 0) if fn.attr == "compile" else ((0, 1) if fn.attr in INLINE_RE_METHODS else (0, 0))
        )
    if isinstance(fn, ast.Name):
        return (1, 0) if fn.id in comp else ((0, 1) if fn.id in inline else (0, 0))
    return 0, 0


def _count_regex_calls(source: str) -> tuple[int, int]:
    """Return ``(re_compile_count, inline_re_call_count)`` via AST inspection."""
    tree = ast.parse(source)
    b = _collect_re_bindings(tree)
    cts = [_classify_re_call(n.func, *b) for n in ast.walk(tree) if isinstance(n, ast.Call)]
    return sum(c for c, _ in cts), sum(i for _, i in cts)


def _iter_ast_symbol_names(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.add(node.name)
        elif isinstance(node, ast.alias):
            found.update((node.name, node.asname) if node.asname else (node.name,))
    return found


def _iter_python_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.py") if p.is_file()) if root.exists() else []


def _iter_cli_pipeline_files(src_root: Path) -> list[Path]:
    cli = src_root / "cli"
    return (
        sorted({*cli.glob("role_pipeline*.py"), *_iter_python_files(cli / "pipeline")})
        if cli.exists()
        else []
    )


def check_regex_ceilings(src_root: Path) -> list[str]:
    """Check AST regex ceilings across curation_pipeline, subpackages, and CLI pipeline modules."""
    hits: list[str] = []
    croot = src_root / "application" / "curation_pipeline"

    def _tot(paths: list[Path]) -> int:
        return sum(sum(_count_regex_calls(p.read_text("utf-8"))) for p in paths)

    for sub, cap in (
        ("backends", BACKENDS_REGEX_CEILING),
        ("repair", REPAIR_REGEX_CEILING),
        ("stage1", STAGE1_REGEX_CEILING),
    ):
        if (cnt := _tot(_iter_python_files(croot / sub))) > cap:
            hits.append(f"{_CP}/{sub} regex count {cnt} exceeds ceiling {cap}")
    if (ctot := _tot(_iter_python_files(croot))) > CURATION_PIPELINE_TOTAL_CEILING:
        hits.append(
            f"{_CP} total regex count {ctot} exceeds ceiling {CURATION_PIPELINE_TOTAL_CEILING}"
        )
    if (cli_tot := _tot(_iter_cli_pipeline_files(src_root))) > CLI_ROLE_PIPELINE_TOTAL_CEILING:
        hits.append(
            f"cli/role_pipeline* + cli/pipeline regex count {cli_tot} exceeds ceiling {CLI_ROLE_PIPELINE_TOTAL_CEILING}"
        )
    for rel in CLI_ZERO_REGEX_MODULES:
        if (mp := src_root / rel).is_file():
            src = mp.read_text("utf-8")
            imp, calls = _has_re_import(ast.parse(src)), sum(_count_regex_calls(src))
            if imp or calls > 0:
                hits.append(
                    f"{rel} must have 0 regexes and must not import re (imports_re={imp}, calls={calls})"
                )
    return hits


def check_banned_slop_symbols(src_root: Path) -> list[str]:
    """Check that banned slop symbols and substrings do not exist anywhere under ``src_root``."""
    hits: list[str] = []
    for p in _iter_python_files(src_root):
        text, rel = p.read_text("utf-8"), p.relative_to(src_root).as_posix()
        hits.extend(
            f"banned slop symbol {s} found in {rel}"
            for s in sorted(_iter_ast_symbol_names(ast.parse(text)) & BANNED_SLOP_SYMBOLS)
        )
        low = text.lower()
        hits.extend(
            f"banned slop substring {t!r} found in {rel}"
            for t in BANNED_SLOP_SUBSTRINGS
            if t in low
        )
    return hits


def check_new_file_size_ceilings(src_root: Path) -> list[str]:
    """Check scoped_repair/json_extract caps and <= 650 LOC file ceiling."""
    hits: list[str] = []
    croot = src_root / "application" / "curation_pipeline"
    for rel, cap in (
        ("backends/json_extract.py", JSON_EXTRACT_MAX_LOC),
        ("repair/scoped_repair.py", SCOPED_REPAIR_MAX_LOC),
    ):
        if (t := croot / rel).is_file() and (loc := len(t.read_text("utf-8").splitlines())) > cap:
            hits.append(f"{_CP}/{rel} has {loc} LOC (ceiling {cap})")
    for root, prefix, exempt in (
        (croot, _CP, EXEMPT_OVER_650_CURATION_FILES),
        (src_root / "cli" / "pipeline", "cli/pipeline", frozenset[str]()),
    ):
        for p in _iter_python_files(root):
            rel = p.relative_to(root).as_posix()
            if (
                rel not in exempt
                and (loc := len(p.read_text("utf-8").splitlines())) > NEW_FILE_MAX_LOC
            ):
                hits.append(f"{prefix}/{rel} has {loc} LOC (new-file ceiling {NEW_FILE_MAX_LOC})")
    return hits


def _is_docstring_only_stmt(s: ast.stmt, *, allow_future_annotations: bool = False) -> bool:
    if (
        isinstance(s, ast.Expr)
        and isinstance(s.value, ast.Constant)
        and isinstance(s.value.value, str)
    ):
        return True
    return (
        allow_future_annotations
        and isinstance(s, ast.ImportFrom)
        and s.level == 0
        and s.module == "__future__"
        and len(s.names) == 1
        and s.names[0].name == "annotations"
        and s.names[0].asname is None
    )


def _check_docstring_only_init(
    target: Path, display_rel: str, *, allow_future_annotations: bool = False
) -> str | None:
    if not target.is_file():
        return None
    for s in ast.parse(target.read_text("utf-8")).body:
        if not _is_docstring_only_stmt(s, allow_future_annotations=allow_future_annotations):
            return f"subpackage init must be docstring-only (no compatibility shims): {display_rel}"
    return None


def check_deleted_legacy_and_shims(src_root: Path) -> list[str]:
    """Verify deleted legacy modules stay absent and subpackage __init__.py files stay docstring-only."""
    croot = src_root / "application" / "curation_pipeline"
    hits = [
        f"deleted legacy module reappeared: {_CP}/{r}"
        for r in DELETED_LEGACY_MODULES
        if (croot / r).exists()
    ]
    hits.extend(
        f"deleted legacy module reappeared: {r}"
        for r in DELETED_CLI_LEGACY_MODULES
        if (src_root / r).exists()
    )
    for r in DOCSTRING_ONLY_INITS:
        if err := _check_docstring_only_init(croot / r, f"{_CP}/{r}"):
            hits.append(err)
    if err := _check_docstring_only_init(
        src_root / CLI_PIPELINE_INIT, CLI_PIPELINE_INIT, allow_future_annotations=True
    ):
        hits.append(err)
    return hits


def _compiled_regex_names(tree: ast.AST, aliases: set[str], comp: set[str]) -> set[str]:
    names: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call):
            if _classify_re_call(n.value.func, aliases, comp, set())[0]:
                names.update(t.id for t in n.targets if isinstance(t, ast.Name))
        elif (
            isinstance(n, ast.AnnAssign)
            and isinstance(n.target, ast.Name)
            and isinstance(n.value, ast.Call)
            and _classify_re_call(n.value.func, aliases, comp, set())[0]
        ):
            names.add(n.target.id)
    return names


@dataclass(frozen=True, slots=True)
class _RegexBindings:
    re_aliases: set[str]
    direct_compile: set[str]
    direct_inline: set[str]
    compiled_names: set[str]


def _extract_regex_bindings(tree: ast.AST) -> _RegexBindings:
    a, c, i = _collect_re_bindings(tree)
    return _RegexBindings(a, c, i, _compiled_regex_names(tree, a, c))


def _regex_calls_in_node(node: ast.AST, b: _RegexBindings) -> list[ast.Call]:
    calls: list[ast.Call] = []
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        comp, inline = _classify_re_call(sub.func, b.re_aliases, b.direct_compile, b.direct_inline)
        if (
            comp
            or inline
            or (
                isinstance(sub.func, ast.Attribute)
                and isinstance(sub.func.value, ast.Name)
                and sub.func.value.id in b.compiled_names
                and sub.func.attr in INLINE_RE_METHODS
            )
        ):
            calls.append(sub)
    return calls


def _call_input_tokens(call: ast.Call) -> list[str]:
    toks: list[str] = []
    for arg in (*call.args, *(kw.value for kw in call.keywords)):
        for sub in ast.walk(arg):
            if isinstance(sub, ast.Name):
                toks.append(sub.id)
            elif isinstance(sub, ast.Attribute):
                toks.append(sub.attr)
            elif (
                isinstance(sub, ast.Subscript)
                and isinstance(sub.slice, ast.Constant)
                and isinstance(sub.slice.value, str)
            ):
                toks.append(sub.slice.value)
            elif (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "get"
                and sub.args
                and isinstance(sub.args[0], ast.Constant)
                and isinstance(sub.args[0].value, str)
            ):
                toks.append(sub.args[0].value)
    return toks


def _domain_match(ident: str) -> str | None:
    low = ident.lower()
    return next((tok for tok in FORBIDDEN_REGEX_DOMAIN_TOKENS if tok in low), None)


def _scan_cli_verdict_patterns(tree: ast.AST, rel: str, b: _RegexBindings) -> list[str]:
    hits = [
        f"prohibited regex variable {n} ({t}) in cli/pipeline/{rel}"
        for n in sorted(b.compiled_names)
        if (t := _domain_match(n))
    ]
    for call in _regex_calls_in_node(tree, b):
        pat = call.args[0] if call.args else None
        if isinstance(pat, ast.Constant) and isinstance(pat.value, str):
            low = pat.value.lower()
            if tok := next((t for t in PROHIBITED_CLI_VERDICT_PATTERN_TOKENS if t in low), None):
                hits.append(
                    f"prohibited verdict-Markdown regex pattern ({tok!r}) in cli/pipeline/{rel}:{call.lineno}"
                )
    return hits


def _scan_prohibited_func_regexes(tree: ast.AST, rel: str, b: _RegexBindings) -> list[str]:
    hits: list[str] = []
    for n in ast.walk(tree):
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) or not (
            rc := _regex_calls_in_node(n, b)
        ):
            continue
        idents = [
            n.name,
            *(a.arg for a in (*n.args.posonlyargs, *n.args.args, *n.args.kwonlyargs)),
            *(t for c in rc for t in _call_input_tokens(c)),
        ]
        if matched := sorted({t for ident in idents if (t := _domain_match(ident))}):
            hits.append(f"prohibited regex over {matched} in {rel}:{n.lineno} ({n.name})")
    return hits


def _scan_prohibited_cli_pipeline_regexes(src_root: Path) -> list[str]:
    hits: list[str] = []
    pipe = src_root / "cli" / "pipeline"
    for p in _iter_python_files(pipe):
        rel, src = p.relative_to(pipe).as_posix(), p.read_text("utf-8")
        tree = ast.parse(src)
        syms = sorted(_iter_ast_symbol_names(tree) & PROHIBITED_CLI_VERDICT_REGEX_SYMBOLS)
        hits.extend(f"prohibited verdict-Markdown symbol {s} in cli/pipeline/{rel}" for s in syms)
        if (total := sum(_count_regex_calls(src))) == 0:
            continue
        if rel in PROHIBITED_CLI_REGEX_MODULES:
            hits.append(f"prohibited regex use in cli/pipeline/{rel} ({total} call(s))")
            continue
        b = _extract_regex_bindings(tree)
        hits.extend(_scan_cli_verdict_patterns(tree, rel, b))
        hits.extend(_scan_prohibited_func_regexes(tree, f"cli/pipeline/{rel}", b))
    return hits


def check_prohibited_regex_uses(src_root: Path) -> list[str]:
    """Catch prohibited regex modules and regexes over prose/verdicts/errors/diffs/model output."""
    hits: list[str] = []
    croot = src_root / "application" / "curation_pipeline"
    for path in _iter_python_files(croot):
        rel, src = path.relative_to(croot).as_posix(), path.read_text("utf-8")
        total = sum(_count_regex_calls(src))
        if total == 0:
            continue
        if rel in PROHIBITED_REGEX_MODULES or rel.split("/", 1)[0] in PROHIBITED_REGEX_SUBPACKAGES:
            hits.append(f"prohibited regex use in {_CP}/{rel} ({total} call(s))")
            continue
        tree = ast.parse(src)
        hits.extend(
            _scan_prohibited_func_regexes(tree, f"{_CP}/{rel}", _extract_regex_bindings(tree))
        )
    hits.extend(_scan_prohibited_cli_pipeline_regexes(src_root))
    return hits


def _is_write_open_call(node: ast.Call) -> bool:
    if isinstance(node.func, ast.Name) and node.func.id == "open":
        idx = 1
    elif isinstance(node.func, ast.Attribute) and node.func.attr == "open":
        idx = 0
    else:
        return False
    m = next(
        (kw.value for kw in node.keywords if kw.arg == "mode"),
        node.args[idx] if len(node.args) > idx else None,
    )
    return (
        isinstance(m, ast.Constant)
        and isinstance(m.value, str)
        and any(c in m.value for c in WRITE_OPEN_MODES)
    )


def _stage_write_violation(node: ast.Call, rel: str) -> list[str]:
    found: list[str] = []
    fn = node.func
    if isinstance(fn, ast.Attribute):
        if fn.attr in FORBIDDEN_STAGE_WRITE_METHODS:
            found.append(f"direct stage file write .{fn.attr}() in {rel}:{node.lineno}")
        elif (
            isinstance(fn.value, ast.Name)
            and fn.value.id in {"os", "shutil"}
            and fn.attr in FORBIDDEN_STAGE_WRITE_CALLS
        ):
            found.append(
                f"direct stage file write {fn.value.id}.{fn.attr}() in {rel}:{node.lineno}"
            )
    elif isinstance(fn, ast.Name) and fn.id in RECEIPT_ATOMIC_WRITE_FUNCS:
        found.append(f"direct stage file write {fn.id}() in {rel}:{node.lineno}")
    if _is_write_open_call(node):
        found.append(f"direct stage file write open(..., write mode) in {rel}:{node.lineno}")
    return found


def check_no_direct_stage_writes(src_root: Path) -> list[str]:
    """Verify stage0..stage3 modules perform no direct filesystem writes."""

    curation_root = src_root / "application" / "curation_pipeline"
    return [
        msg
        for subpkg in STAGE_SUBPACKAGES
        for path in _iter_python_files(curation_root / subpkg)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        for msg in _stage_write_violation(node, path.relative_to(curation_root).as_posix())
    ]


def _expr_mentions_receipt(expr: ast.AST | None) -> bool:
    if expr is None:
        return False
    return any(
        (isinstance(sub, ast.Name) and "receipt" in sub.id.lower())
        or (isinstance(sub, ast.Attribute) and "receipt" in sub.attr.lower())
        for sub in ast.walk(expr)
    )


def _collect_receipt_call_bindings(tree: ast.AST) -> _ReceiptBindings:
    locks, writes, labels = {"exclusive_file_lock"}, set(FORBIDDEN_RECEIPT_WRITE_FUNCS), set[str]()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            for a in n.names:
                loc = a.asname or a.name
                if a.name == "exclusive_file_lock":
                    locks.add(loc)
                if a.name in FORBIDDEN_RECEIPT_WRITE_FUNCS:
                    writes.add(loc)
        elif (
            isinstance(n, ast.Assign)
            and isinstance(n.value, ast.Constant)
            and n.value.value == RECEIPT_LOCK_LABEL
        ):
            labels.update(t.id for t in n.targets if isinstance(t, ast.Name))
        elif (
            isinstance(n, ast.AnnAssign)
            and isinstance(n.target, ast.Name)
            and isinstance(n.value, ast.Constant)
            and n.value.value == RECEIPT_LOCK_LABEL
        ):
            labels.add(n.target.id)
    return locks, writes, labels


def _is_receipt_lock_call(call: ast.Call, locks: set[str], labels: set[str]) -> bool:
    fn = call.func
    is_lock = (isinstance(fn, ast.Name) and fn.id in locks) or (
        isinstance(fn, ast.Attribute) and fn.attr == "exclusive_file_lock"
    )
    if not is_lock:
        return False
    args = [*call.args[1:], *(kw.value for kw in call.keywords if kw.arg in {None, "label"})]
    return any(
        (isinstance(a, ast.Constant) and a.value == RECEIPT_LOCK_LABEL)
        or (isinstance(a, ast.Name) and a.id in labels)
        for a in args
    )


def _call_target_name(func: ast.expr) -> str | None:
    return (
        func.id
        if isinstance(func, ast.Name)
        else (func.attr if isinstance(func, ast.Attribute) else None)
    )


def _receipt_call_violation(node: ast.Call, rel: str, bindings: _ReceiptBindings) -> str | None:
    locks, writes, labels = bindings
    loc = f"outside {CLI_SEAT_STORE_MODULE}: {rel}:{node.lineno}"
    if _is_receipt_lock_call(node, locks, labels):
        return f"direct receipt lock exclusive_file_lock(..., {RECEIPT_LOCK_LABEL!r}) {loc}"
    tgt = _call_target_name(node.func)
    if tgt in writes:
        return f"direct receipt writer {tgt}() {loc}"
    if (
        isinstance(node.func, ast.Attribute)
        and node.func.attr in RECEIPT_PATH_WRITE_METHODS
        and _expr_mentions_receipt(node.func.value)
    ):
        return f"direct receipt path .{node.func.attr}() {loc}"
    if tgt in RECEIPT_REPLACE_FUNCS and any(
        _expr_mentions_receipt(a) for a in (*node.args[:2], *(kw.value for kw in node.keywords))
    ):
        return f"direct receipt replace {tgt}() {loc}"
    if tgt in RECEIPT_ATOMIC_WRITE_FUNCS:
        dest = (
            node.args[0]
            if node.args
            else next((kw.value for kw in node.keywords if kw.arg == "path"), None)
        )
        if _expr_mentions_receipt(dest):
            return f"direct receipt atomic write {tgt}() {loc}"
    return None


def _find_pipeline_receipt_write_violations(source: str, rel: str) -> list[str]:
    """Flag any direct receipt lock, receipt writer call, or receipt path write in ``source``."""
    tree = ast.parse(source)
    b = _collect_receipt_call_bindings(tree)
    return [
        m
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and (m := _receipt_call_violation(n, rel, b))
    ]


def _import_aliases(tree: ast.AST, symbol: str) -> set[str]:
    names = {symbol}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            names.update(a.asname or a.name for a in n.names if a.name == symbol)
    return names


def _seat_store_receipt_primitives(source: str) -> tuple[bool, bool, list[int]]:
    tree = ast.parse(source)
    locks, writes, labels = _collect_receipt_call_bindings(tree)
    replaces = _import_aliases(tree, "_replace_receipt_bytes")
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    has_lock = any(_is_receipt_lock_call(c, locks, labels) for c in calls)
    has_write = any(
        (nm := _call_target_name(c.func)) in writes and nm == "_write_receipt" for c in calls
    )
    return has_lock, has_write, [c.lineno for c in calls if _call_target_name(c.func) in replaces]


def _check_receipt_files_atomic_write(src_root: Path) -> list[str]:
    rf = CLI_RECEIPT_FILES_MODULE
    if not (path := src_root / rf).is_file():
        return []
    tree = ast.parse(path.read_text("utf-8"))
    fn = next(
        (
            n
            for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_replace_receipt_bytes"
        ),
        None,
    )
    if fn is None:
        return [f"{rf} must define _replace_receipt_bytes"]
    aliases, calls = (
        _import_aliases(tree, "atomic_write_text"),
        [n for n in ast.walk(fn) if isinstance(n, ast.Call)],
    )
    hits: list[str] = []
    if not any(_call_target_name(c.func) in aliases for c in calls):
        hits.append(f"{rf}:_replace_receipt_bytes must call atomic_write_text")
    if any(_call_target_name(c.func) == "atomic_replace" for c in calls):
        hits.append(f"{rf}:_replace_receipt_bytes must not call atomic_replace")
    return hits


type _FuncNode = ast.FunctionDef | ast.AsyncFunctionDef
type _ReceiptBindings = tuple[set[str], set[str], set[str]]


def _is_guided_call(n: ast.AST) -> bool:
    return isinstance(n, ast.Call) and _call_target_name(n.func) == "is_guided_pipeline_receipt"


def _guided_expr_can_be(e: ast.AST, truth: bool, guided: bool) -> bool:
    if _is_guided_call(e):
        return truth == guided
    if isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.Not):
        return _guided_expr_can_be(e.operand, not truth, guided)
    if isinstance(e, ast.BoolOp) and isinstance(e.op, (ast.And, ast.Or)):
        want_all = isinstance(e.op, ast.And) == truth
        return (all if want_all else any)(_guided_expr_can_be(v, truth, guided) for v in e.values)
    return True


def _stmt_exits(s: ast.stmt) -> bool:
    if isinstance(s, (ast.Return, ast.Raise)):
        return True
    if isinstance(s, ast.If):
        return bool(s.orelse) and _stmts_always_exit(s.body) and _stmts_always_exit(s.orelse)
    if isinstance(s, (ast.With, ast.AsyncWith)):
        return _stmts_always_exit(s.body)
    if isinstance(s, (ast.Try, ast.TryStar)):
        return _stmts_always_exit(s.finalbody) or (
            (_stmts_always_exit(s.body) or _stmts_always_exit(s.orelse))
            and all(_stmts_always_exit(h.body) for h in s.handlers)
        )
    return False


def _stmts_always_exit(stmts: list[ast.stmt]) -> bool:
    return any(_stmt_exits(s) for s in stmts)


class _SharedCallerWalker:
    def __init__(self, rel: str, b: _ReceiptBindings, by_name: dict[str, list[_FuncNode]]) -> None:
        self.rel, self.b, self.by_name = rel, b, by_name
        self.hits: list[str] = []
        self.edges: list[tuple[_FuncNode, bool, bool]] = []

    def _scan(self, node: ast.AST | None, g: bool, arm: bool) -> None:
        if node is None:
            return
        locks, _, labels = self.b
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            if (m := _receipt_call_violation(sub, self.rel, self.b)) and (
                arm or (g and not _is_receipt_lock_call(sub, locks, labels))
            ):
                self.hits.append(m)
            if (nm := _call_target_name(sub.func)) in self.by_name:
                self.edges.extend((t, g, arm) for t in self.by_name[nm])

    def _walk_if(self, s: ast.If, g: bool, arm: bool) -> tuple[bool, bool]:
        self._scan(s.test, g, arm)
        if g and any(_is_guided_call(sub) for sub in ast.walk(s.test)):
            bg, eg = (
                _guided_expr_can_be(s.test, True, True),
                _guided_expr_can_be(s.test, False, True),
            )
            ba = bg and (arm or not eg or not _guided_expr_can_be(s.test, True, False))
            ea = eg and (arm or not bg or not _guided_expr_can_be(s.test, False, False))
        else:
            bg, eg, ba, ea = g, g, arm, arm
        self.walk(s.body, bg, ba)
        self.walk(s.orelse, eg, ea)
        bf, ef = not _stmts_always_exit(s.body), not _stmts_always_exit(s.orelse)
        ng = (bf and bg) or (ef and eg)
        return ng, ((ba if not ef else (ea if not bf else (ba and ea))) if ng else False)

    def _walk_nested(self, s: ast.stmt, g: bool, arm: bool) -> bool:
        if isinstance(s, (ast.For, ast.AsyncFor, ast.While)):
            self._scan(s.iter if isinstance(s, (ast.For, ast.AsyncFor)) else s.test, g, arm)
            self.walk(s.body, g, arm)
            self.walk(s.orelse, g, arm)
        elif isinstance(s, (ast.Try, ast.TryStar)):
            for blk in (s.body, *(h.body for h in s.handlers), s.orelse, s.finalbody):
                self.walk(blk, g, arm)
        elif isinstance(s, ast.Match):
            self._scan(s.subject, g, arm)
            for c in s.cases:
                self._scan(c.guard, g, arm)
                self.walk(c.body, g, arm)
        elif isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.walk(s.body, g, arm)
        else:
            return False
        return True

    def walk(self, stmts: list[ast.stmt], g: bool, arm: bool) -> None:
        for s in stmts:
            if isinstance(s, ast.If):
                g, arm = self._walk_if(s, g, arm)
            elif isinstance(s, (ast.With, ast.AsyncWith)):
                for it in s.items:
                    self._scan(it.context_expr, g, arm)
                self.walk(s.body, g, arm)
                if _stmts_always_exit(s.body):
                    g, arm = False, False
            elif not self._walk_nested(s, g, arm):
                self._scan(s, g, arm)
                if isinstance(s, (ast.Return, ast.Raise)):
                    g, arm = False, False


def _trace_shared_callers(
    funcs: list[_FuncNode],
    defaults: dict[_FuncNode, _SharedCallerWalker],
    walk_in_arm: Callable[[_FuncNode], _SharedCallerWalker],
) -> list[str]:
    callers: dict[_FuncNode, set[_FuncNode]] = {fn: set() for fn in funcs}
    for fn, w in defaults.items():
        for t in {tgt for tgt, _, _ in w.edges if tgt is not fn}:
            callers[t].add(fn)
    roots = [fn for fn in funcs if not fn.name.startswith("_") or not callers[fn]]
    seen: set[tuple[_FuncNode, bool]] = {(fn, False) for fn in roots}
    q, cg, cng, hits = list(seen), set(roots), set[_FuncNode](), list[str]()
    while q:
        fn, arm = q.pop()
        w = walk_in_arm(fn) if arm else defaults[fn]
        hits.extend(f"{m} ({fn.name})" for m in w.hits)
        for t, g, a in w.edges:
            if not g:
                cng.add(t)
                continue
            cg.add(t)
            if (t, a) not in seen:
                seen.add((t, a))
                q.append((t, a))
    for fn in funcs:
        if fn not in cg and not (fn.name.startswith("_") and fn in cng):
            hits.extend(f"{m} ({fn.name})" for m in defaults[fn].hits)
    return list(dict.fromkeys(hits))


def _check_shared_cli_receipt_caller(source: str, rel: str) -> list[str]:
    tree = ast.parse(source)
    syms = _iter_ast_symbol_names(tree)
    if "PipelineSeatStore" not in syms or "is_guided_pipeline_receipt" not in syms:
        return [f"shared caller {rel} must route guided receipt writes through PipelineSeatStore"]
    b = _collect_receipt_call_bindings(tree)
    funcs = [
        n
        for top in tree.body
        for n in (top.body if isinstance(top, ast.ClassDef) else (top,))
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    by_name: dict[str, list[_FuncNode]] = {}
    for fn in funcs:
        by_name.setdefault(fn.name, []).append(fn)

    def _walk(fn: _FuncNode, arm: bool) -> _SharedCallerWalker:
        w = _SharedCallerWalker(rel, b, by_name)
        w.walk(fn.body, True, arm)
        return w

    return _trace_shared_callers(
        funcs, {f: _walk(f, False) for f in funcs}, lambda f: _walk(f, True)
    )


def check_single_writer_receipt_ownership(src_root: Path) -> list[str]:
    """Enforce single-writer receipt ownership across pipeline, seat_store, receipt_files, and shared cli/ callers."""
    hits: list[str] = []
    pipe, curate, mod = (
        src_root / "cli" / "pipeline",
        src_root / "cli" / "curate.py",
        CLI_SEAT_STORE_MODULE,
    )
    if pipe.is_dir() or curate.is_file():
        if not (sp := src_root / mod).is_file():
            hits.append(f"single-writer receipt store missing: {mod}")
        else:
            has_lock, has_write, bypasses = _seat_store_receipt_primitives(sp.read_text("utf-8"))
            if not has_lock:
                hits.append(f"{mod} must own exclusive_file_lock(..., {RECEIPT_LOCK_LABEL!r})")
            if not has_write:
                hits.append(f"{mod} must own _write_receipt(...) persistence")
            if bypasses:
                hits.append(f"{mod} must not call _replace_receipt_bytes directly ({bypasses})")
        tgts = [p for p in _iter_python_files(pipe) if p.relative_to(src_root).as_posix() != mod]
        if curate.is_file():
            tgts.append(curate)
        for p in sorted(tgts):
            rel = p.relative_to(src_root).as_posix()
            hits.extend(_find_pipeline_receipt_write_violations(p.read_text("utf-8"), rel))
    hits.extend(_check_receipt_files_atomic_write(src_root))
    for rel in CLI_SHARED_RECEIPT_CALLERS:
        if (sp := src_root / rel).is_file():
            hits.extend(_check_shared_cli_receipt_caller(sp.read_text("utf-8"), rel))
    return hits


def check_all_rails(src_root: Path) -> list[str]:
    """Run every curation-pipeline architectural rail over ``src_root``."""
    checks = (
        check_regex_ceilings,
        check_prohibited_regex_uses,
        check_banned_slop_symbols,
        check_new_file_size_ceilings,
        check_deleted_legacy_and_shims,
        check_no_direct_stage_writes,
        check_single_writer_receipt_ownership,
    )
    return [hit for fn in checks for hit in fn(src_root)]


def _synthetic_tree(
    checker: Callable[[Path], list[str]], files: tuple[tuple[str, str], ...]
) -> list[str]:
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        for rel, content in files:
            tgt = root / rel
            tgt.parent.mkdir(parents=True, exist_ok=True)
            tgt.write_text(content, encoding="utf-8")
        return checker(root)


def _synthetic_violations(
    checker: Callable[[Path], list[str]], rel: str, content: str
) -> list[str]:
    return _synthetic_tree(checker, ((rel, content),))


class CurationPipelineRailsTests(unittest.TestCase):
    """Verify live repository compliance and synthetic violation detection for all rails."""

    def _assert_hit(self, hits: list[str], needle: str, ctx: str = "") -> None:
        self.assertTrue(any(needle in m for m in hits), f"{ctx or needle}: {hits}")

    def test_curation_pipeline_rails_and_synthetic_violations(self) -> None:
        with self.subTest("live_repository_passes_all_rails"):
            self.assertEqual(check_all_rails(SRC_ROOT), [])

        with self.subTest("synthetic_clean_tree_passes"):
            clean_files: tuple[tuple[str, str], ...] = (
                (f"{_CP}/clean.py", "X = 1\n"),
                (f"{_CP}/stage1/__init__.py", '"""S1."""\n'),
                (CLI_PIPELINE_INIT, '"""Pipeline."""\nfrom __future__ import annotations\n'),
                (
                    CLI_SEAT_STORE_MODULE,
                    'def save(p, d):\n    with exclusive_file_lock(p, "role execution receipt"):\n        _write_receipt(p, d)\n',
                ),
                *(
                    (r, "def verify(doc):\n    return doc.verdict\n")
                    for r in CLI_ZERO_REGEX_MODULES
                ),
                (
                    "cli/pipeline/observer_journal.py",
                    'import re\n_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")\n'
                    "def require_safe_id(raw, label):\n    return _SAFE_ID_RE.fullmatch(raw)\n",
                ),
                (
                    "cli/pipeline/clean.py",
                    "def commit(receipt_path, report_path, receipt):\n"
                    "    PipelineSeatStore.transition(receipt_path, None, lambda cur: cur)\n"
                    "    atomic_write_text(report_path, render(receipt))\n",
                ),
            )
            self.assertEqual(_synthetic_tree(check_all_rails, clean_files), [])

        self._check_synthetic_subpackage_and_cli_regex_rails()
        self._check_synthetic_curation_aggregate_regex_rails()
        self._check_synthetic_slop_and_size_rails()
        self._check_synthetic_legacy_shim_and_stage_write_rails()
        self._check_synthetic_cli_pipeline_rails()
        self._check_synthetic_single_writer_gate()
        self._check_synthetic_shared_cli_callers()

    def _check_synthetic_subpackage_and_cli_regex_rails(self) -> None:
        syn, chk = _synthetic_violations, check_regex_ceilings
        with self.subTest("synthetic_zero_regex_subpackages"):
            for sub in ("backends", "repair", "stage1"):
                for lbl, body in (
                    ("compiled", "import re\nP = re.compile(r'x')\n"),
                    ("inline", "from re import match\nmatch('a', 'a')\n"),
                ):
                    hits = syn(chk, f"{_CP}/{sub}/bad.py", body)
                    self._assert_hit(hits, f"/{sub} regex count", f"{sub}/{lbl}")
        with self.subTest("synthetic_cli_regex_ceiling_exceeded"):
            body = "from re import compile as rc\n" + "".join(
                f"P{i} = rc(r'x')\n" for i in range(CLI_ROLE_PIPELINE_TOTAL_CEILING + 1)
            )
            hits = syn(chk, "cli/pipeline/overflow.py", body)
            self._assert_hit(hits, "cli/role_pipeline* + cli/pipeline regex count")

    def _check_synthetic_curation_aggregate_regex_rails(self) -> None:
        syn, chk, cap = _synthetic_violations, check_regex_ceilings, CURATION_PIPELINE_TOTAL_CEILING
        with self.subTest("synthetic_curation_aggregate_boundary_composition_independent"):

            def _comp(n: int) -> str:
                return "".join(f"P{i} = re.compile(r'x')\n" for i in range(n))

            mix = "".join(
                "regex.match('a', 'a')\n" if i % 2 == 0 else "search('a', 'a')\n"
                for i in range(cap)
            )
            for lbl, body in (
                ("12_compiled_0_inline", "import re\n" + _comp(cap)),
                ("0_compiled_12_inline", "import re as regex\nfrom re import search\n" + mix),
                ("11_compiled_1_inline", "import re\n" + _comp(cap - 1) + "re.match('a', 'a')\n"),
            ):
                self.assertEqual(syn(chk, f"{_CP}/at_ceiling.py", body), [], lbl)
            for lbl, body in (
                ("12_compiled_1_inline", "import re\n" + _comp(cap) + "re.match('a', 'a')\n"),
                ("0_compiled_13_inline", "import re\n" + "re.search('a', 'a')\n" * (cap + 1)),
            ):
                hits = syn(chk, f"{_CP}/overflow.py", body)
                self._assert_hit(hits, f"total regex count {cap + 1} exceeds ceiling {cap}", lbl)

    def _check_synthetic_slop_and_size_rails(self) -> None:
        syn, st = _synthetic_violations, _synthetic_tree
        slop, sz = check_banned_slop_symbols, check_new_file_size_ceilings
        with self.subTest("synthetic_banned_slop_symbols_and_substrings_caught"):
            for sym in sorted(BANNED_SLOP_SYMBOLS):
                self._assert_hit(syn(slop, "application/other.py", f"{sym} = None\n"), sym)
            for tok in BANNED_SLOP_SUBSTRINGS:
                self._assert_hit(syn(slop, "application/other.py", f'X = "{tok}>"\n'), tok)
        with self.subTest("synthetic_file_and_package_size_ceilings_caught"):
            big = "x = 1\n" * (NEW_FILE_MAX_LOC + 1)
            exempt = (
                (f"{_CP}/batching.py", "x = 1\n" * 659),
                (f"{_CP}/backends/host_seat.py", big),
            )
            self.assertEqual(st(sz, exempt), [])
            over = (
                *exempt,
                (f"{_CP}/brand_new.py", big),
                ("cli/pipeline/brand_new.py", big),
                (f"{_CP}/backends/json_extract.py", "x = 1\n" * (JSON_EXTRACT_MAX_LOC + 1)),
                (f"{_CP}/repair/scoped_repair.py", "x = 1\n" * (SCOPED_REPAIR_MAX_LOC + 1)),
            )
            hits = st(sz, over)
            self.assertEqual(len(hits), 4, hits)
            for nm in _words(
                "brand_new.py cli/pipeline/brand_new.py json_extract.py scoped_repair.py"
            ):
                self._assert_hit(hits, nm)

    def _check_synthetic_legacy_shim_and_stage_write_rails(self) -> None:
        syn = _synthetic_violations
        leg, sw = check_deleted_legacy_and_shims, check_no_direct_stage_writes
        with self.subTest("synthetic_deleted_legacy_module_caught"):
            self._assert_hit(syn(leg, f"{_CP}/card_editor.py", "X = 1\n"), "card_editor.py")
        with self.subTest("synthetic_subpackage_init_shim_caught"):
            h = syn(leg, f"{_CP}/stage2/__init__.py", "from .dtos import StoredId\n")
            self._assert_hit(h, "docstring-only")
        with self.subTest("synthetic_prohibited_regex_use_below_ceiling_caught"):
            cases = (
                ("prompts_scrub", f"{_CP}/prompts.py", "import re\nP = re.compile(r'/tmp/\\S+')\n"),
                ("stage2_regex", f"{_CP}/stage2/bad.py", "import re\nre.search(r'x', 'x')\n"),
                ("stage3_regex", f"{_CP}/stage3/bad.py", "import re\nre.sub(r'x', '', 'x')\n"),
                (
                    "prose_verdict",
                    f"{_CP}/stage0/extra.py",
                    "import re\nP = re.compile(r'MF-\\d+')\ndef parse_verdict(verdict_text: str):\n    return P.findall(verdict_text)\n",
                ),
                (
                    "error_diff",
                    f"{_CP}/helper.py",
                    "import re\ndef clean(error_msg: str, diff_text: str):\n    return re.sub(r'a', 'b', error_msg + diff_text)\n",
                ),
                (
                    "neutral_batch",
                    f"{_CP}/batching.py",
                    "import re\ndef clean(item):\n    return re.sub('x', '', item['error'])\n",
                ),
            )
            for lbl, rel, code in cases:
                self.assertEqual(syn(check_regex_ceilings, rel, code), [], f"{lbl} below ceiling")
                self.assertTrue(syn(check_prohibited_regex_uses, rel, code), f"expected {lbl}")
        with self.subTest("synthetic_direct_stage_write_caught"):
            for lbl, code in (
                ("write_text", "from pathlib import Path\nPath('a').write_text('x')\n"),
                ("atomic", "atomic_write_text('a', 'x')\n"),
                ("open_w", "open('a', 'w')\n"),
                ("open_kw_a", "open('a', mode='a')\n"),
                ("path_open_w", "from pathlib import Path\nPath('a').open('w')\n"),
                ("var_open_a", "p.open('a+')\n"),
                ("path_open_kw_w", "from pathlib import Path\nPath('a').open(mode='w')\n"),
                ("os_replace", "import os\nos.replace('a', 'b')\n"),
            ):
                self.assertTrue(syn(sw, f"{_CP}/stage1/bad.py", code), lbl)
            for lbl, code in (
                ("open_r", "open('a', 'r')\n"),
                ("path_open_r", "from pathlib import Path\nPath('a').open('r')\n"),
                ("path_open_default", "from pathlib import Path\nPath('a').open()\n"),
            ):
                self.assertEqual(syn(sw, f"{_CP}/stage1/ok.py", code), [], lbl)

    def _check_synthetic_cli_pipeline_rails(self) -> None:
        syn = _synthetic_violations
        leg, proh = check_deleted_legacy_and_shims, check_prohibited_regex_uses
        with self.subTest("synthetic_cli_intake_memory_pass_repair_zero_regex_and_no_re_import"):
            for rel in CLI_ZERO_REGEX_MODULES:
                for lbl, code in (
                    ("unused_re", "import re\nX = 1\n"),
                    ("from_re", "from re import Pattern\nX = 1\n"),
                    ("inline", "import re\nre.match('a', 'a')\n"),
                ):
                    self._assert_hit(syn(check_regex_ceilings, rel, code), rel, f"{rel}/{lbl}")
        with self.subTest("synthetic_cli_verdict_markdown_regex_prohibited"):
            for lbl, code in (
                (
                    "table_pat",
                    'import re\nP = re.compile(r"^\\| recommendation \\| (PASS|BLOCK)")\n',
                ),
                ("verdict_fn", "def verdict_file_declares_pass(path):\n    return True\n"),
                (
                    "verdict_inline",
                    "import re\ndef check(verdict_text):\n    return re.search('x', verdict_text)\n",
                ),
            ):
                self.assertTrue(syn(proh, "cli/pipeline/dispatch.py", code), lbl)
        with self.subTest("synthetic_cli_deleted_legacy_and_init_shim_caught"):
            for rel in DELETED_CLI_LEGACY_MODULES:
                self._assert_hit(syn(leg, rel, "X = 1\n"), rel)
            h = syn(leg, CLI_PIPELINE_INIT, '"""D."""\nfrom .seat_store import X\n')
            self._assert_hit(h, CLI_PIPELINE_INIT)

    def _check_synthetic_single_writer_gate(self) -> None:
        with self.subTest("synthetic_single_writer_receipt_ownership_ast_gate"):
            ce_rel = "cli/pipeline/curate_execution.py"
            for lbl, code in (
                ("write_receipt", "_write_receipt(path, data)\n"),
                ("write_receipt_attr", "receipts._write_receipt(path, data)\n"),
                ("write_receipt_alias", "from m import _write_receipt as wr\nwr(p, d)\n"),
                ("write_role_receipt", "write_role_execution_receipt(path, data)\n"),
                ("replace_receipt_bytes", "_replace_receipt_bytes(path, b'{}')\n"),
                ("lock_pos", 'exclusive_file_lock(path, "role execution receipt")\n'),
                ("lock_kw", 'exclusive_file_lock(path, label="role execution receipt")\n'),
                ("lock_const", 'LBL = "role execution receipt"\nexclusive_file_lock(path, LBL)\n'),
                ("receipt_write_text", "receipt_path.write_text('{}')\n"),
                ("receipt_write_bytes", "self.receipt_file.write_bytes(b'{}')\n"),
                ("os_replace_receipt", "import os\nos.replace(tmp_path, receipt_path)\n"),
                ("atomic_write_receipt", "atomic_write_text(receipt_path, payload)\n"),
            ):
                self.assertTrue(_find_pipeline_receipt_write_violations(code, ce_rel), lbl)
            clean = (
                "def commit(receipt_path, report_path, binding_path, receipt):\n"
                '    with exclusive_file_lock(binding_path, "pipeline observer binding"):\n'
                "        binding_path.write_text('{}', encoding='utf-8')\n"
                "    PipelineSeatStore.transition(receipt_path, None, lambda cur: cur)\n"
                "    atomic_write_text(report_path, render(receipt))\n"
                "    report_path.write_text(render(receipt), encoding='utf-8')\n"
            )
            self.assertEqual(_find_pipeline_receipt_write_violations(clean, ce_rel), [])
            hits = _synthetic_tree(
                check_single_writer_receipt_ownership,
                (
                    (CLI_SEAT_STORE_MODULE, "X = 1\n"),
                    ("cli/curate.py", "_write_receipt(path, data)\n"),
                ),
            )
            for needle in ("exclusive_file_lock", "_write_receipt", "cli/curate.py"):
                self._assert_hit(hits, needle)

    def _check_synthetic_shared_cli_callers(self) -> None:
        chk = check_single_writer_receipt_ownership
        with self.subTest("synthetic_seat_store_bypass_receipt_files_and_shared_cli_callers"):
            store_ok = 'def save(p, d):\n    with exclusive_file_lock(p, "role execution receipt"):\n        _write_receipt(p, d)\n'
            bad = _synthetic_tree(
                chk,
                (
                    (CLI_SEAT_STORE_MODULE, store_ok + "        _replace_receipt_bytes(p, d)\n"),
                    (
                        CLI_RECEIPT_FILES_MODULE,
                        "def _replace_receipt_bytes(p, d):\n    atomic_replace(p, p)\n",
                    ),
                    ("cli/paseo_role_tools.py", "def _collect(p, r):\n    _write_receipt(p, r)\n"),
                    (
                        "cli/role_held_messages.py",
                        "def _ok(p, r):\n    if is_guided_pipeline_receipt(r):\n"
                        "        return PipelineSeatStore.transition(p, None, lambda c: c)\n"
                        "    _write_receipt(p, r)\ndef _unguarded(p, r):\n    _write_receipt(p, r)\n",
                    ),
                ),
            )
            for needle in (
                "_replace_receipt_bytes",
                "atomic_write_text",
                "atomic_replace",
                "cli/paseo_role_tools.py",
                "_unguarded",
            ):
                self._assert_hit(bad, needle)
            ok_files = (
                (CLI_SEAT_STORE_MODULE, store_ok),
                (
                    CLI_RECEIPT_FILES_MODULE,
                    "def _replace_receipt_bytes(p, d):\n    atomic_write_text(p, '{}', mode=0o600)\n",
                ),
                (
                    "cli/role_held_store.py",
                    "def _settle_ordinary(p, r):\n    _write_receipt(p, r)\n"
                    "def settle_held_store(p, r):\n    if is_guided_pipeline_receipt(r):\n"
                    "        return PipelineSeatStore.transition(p, None, lambda c: c)\n"
                    "    _settle_ordinary(p, r)\n",
                ),
            )
            self.assertEqual(_synthetic_tree(chk, ok_files), [])

        with self.subTest("synthetic_shared_caller_guided_branch_negative_controls"):
            rel = "cli/paseo_role_tools.py"
            base = (
                "def _persist(p, r):\n    return PipelineSeatStore.transition(p, None, lambda c: c)\n"
                "def _collect(p, r):\n    if is_guided_pipeline_receipt(r):\n"
                "        {inject}_persist(p, r)\n        return\n    _write_receipt(p, r)\n"
            )
            self.assertEqual(_check_shared_cli_receipt_caller(base.format(inject=""), rel), [])
            self._assert_hit(
                _check_shared_cli_receipt_caller(
                    base.format(inject="_write_receipt(p, r)\n        "), rel
                ),
                "_write_receipt",
                "additional guided direct write",
            )
            self._assert_hit(
                _check_shared_cli_receipt_caller(
                    base.format(
                        inject='with exclusive_file_lock(p, "role execution receipt"):\n            pass\n        '
                    ),
                    rel,
                ),
                "exclusive_file_lock",
                "additional guided lock",
            )
            self.assertIn("cli/role_held_reconcile.py", CLI_SHARED_RECEIPT_CALLERS)
