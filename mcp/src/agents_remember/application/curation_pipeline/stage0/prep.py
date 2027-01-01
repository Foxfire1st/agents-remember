"""Stage 0: deterministic AR prep, verbatim diffs, test discovery, and shared-prefix sizing."""

from __future__ import annotations

import ast
import contextlib
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from agents_remember.application.curation_pipeline.backends.token_gate import count_tokens
from agents_remember.application.knowledge_worklist.code import BLOB_DIFF_ARGS
from agents_remember.memory_quality.knowledge_validator.rules_overviews import is_overview

from .. import bundle_gate as _bg
from .. import config as _cfg
from .. import draft as _d
from ..apply import write_card_markdown
from ..ar_bridge import InProcessARBridge, leaf_document_ref, registered_item_kinds
from ..prompts import compact_json
from ..stage1 import renderer as _r

STAGE_PROMPT_HEADROOM_TOKENS: Final[int] = 8_192
_TS_CALL = re.compile(
    r"""^[ \t]*(?P<fn>describe|it|test)(?P<mod>\.(?:only|concurrent|each|skip|todo|skipIf|runIf|fails))?(?:\s*\([^)]*\))?\s*\(\s*(?P<quote>['"`])(?P<title>(?:\\.|(?!(?P=quote)).)*)(?P=quote)""",
    re.MULTILINE,
)
_EXCLUDED_TS = frozenset({".skip", ".todo", ".skipIf", ".runIf", ".fails"})
_TEST_EXT = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_TEST_SUF = ("_test.py", "_test.ts", ".test.ts", ".test.tsx", ".test.js", ".spec.ts", ".spec.js")


@dataclass(frozen=True, slots=True)
class DiscoveredTest:
    path: str
    name: str
    nodeid: str


@dataclass(frozen=True, slots=True)
class SharedPrefixInputs:
    leaf_id: str
    task_doc_rel: str
    changed_files: Sequence[str]
    file_diffs: Mapping[str, str]
    verified_tests: Mapping[str, Sequence[str]]
    system_prompt: str
    prompt_budget: int


@dataclass
class Stage0State:
    leaf_id: str
    task_doc_rel_str: str
    base_commit: str
    bundle: _d.Row
    pass1_citation_fix: _d.Row
    file_diffs: dict[str, str]
    changed_files: list[str]
    verified_test_nodeids: dict[str, list[str]]
    shared_prefix: str = ""
    shared_diff_files: frozenset[str] = field(default_factory=frozenset)
    shared_has_verified_tests: bool = False
    r80_7_relocated_cards: list[str] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    assumption_materialization: _d.Row = field(default_factory=dict)


def run_stage0(
    cfg: _cfg.PipelineConfig, bridge: InProcessARBridge, *, system_prompt: str, prompt_budget: int
) -> Stage0State:
    t0 = time.perf_counter()
    p1 = bridge.citation_fix(dry_run=False)
    bridge.route_index_refresh(dry_run=False)
    bundle = bridge.build_bundle()
    _bg.require_complete_bundle(bundle, stage="stage0.initial")
    validate_bundle_worklist_kinds(bundle)
    reloc = _relocate_bundle_overviews(cfg.memory_root, bundle, tx=bridge.transaction)
    if reloc:
        rep = bridge.citation_fix(documents=list(reloc), dry_run=False)
        bad = ("refused", "unresolved", "unresolvedTargets", "unreadableSidecars", "stale")
        if not rep.get("ok") or any(bool(rep.get(k)) for k in bad):
            _cfg.abort(
                _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"Stage 0 overview fix failed: {rep}"
            )
        bundle = bridge.build_bundle()
        _bg.require_complete_bundle(bundle, stage="stage0.post_overview_relocation")
        validate_bundle_worklist_kinds(bundle)
    mat_fn = getattr(bridge, "materialize_assumptions", None)
    mat: _d.Row = dict(mat_fn()) if callable(mat_fn) else {}
    if mat and not mat.get("ok"):
        _cfg.abort(
            _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"Stage 0 assumption materialization failed: {mat}",
        )
    if mat.get("wrote"):
        bundle = bridge.build_bundle()
        _bg.require_complete_bundle(bundle, stage="stage0.post_assumption_materialization")
        validate_bundle_worklist_kinds(bundle)
    base = _d.sval(_d.as_map(bundle.get("gitMeta")), "baseCommit")
    changed, diffs = capture_file_diffs(cfg.code_root, base)
    pcs = _d.as_maps(bundle.get("proofChanges"))
    tset = {p for p in (*changed, *(_d.sval(e, "path") for e in pcs)) if p and is_test_file(p)}
    scanned = scan_test_files(cfg.code_root, sorted(tset))
    vtests = {p: [c.nodeid for c in cs] for p, cs in scanned.items()}
    lid, td = str(bridge.contract.leaf_id or ""), leaf_document_ref(bridge.contract) or ""
    sinp = SharedPrefixInputs(lid, td, changed, diffs, vtests, system_prompt, prompt_budget)
    sp, sf, ht = build_shared_prefix_if_fits(sinp)
    el = round(time.perf_counter() - t0, 3)
    return Stage0State(
        lid, td, base, bundle, p1, diffs, changed, vtests, sp, sf, ht, reloc, el, mat
    )


def verify_registry_kinds() -> None:
    if unm := sorted(registered_item_kinds() - set(_cfg.SUPPORTED_ITEM_KINDS)):
        _cfg.abort(_cfg.StopReason.UNMAPPED_WORKLIST_KIND, f"unmapped registry kinds: {unm}")


def validate_bundle_worklist_kinds(bundle: Mapping[str, Any]) -> None:
    items = _d.as_maps(_d.as_map(bundle.get("obligations")).get("worklistItems"))
    unk = sorted({k for it in items if (k := _d.sval(it, "kind")) not in _cfg.SUPPORTED_ITEM_KINDS})
    if unk:
        _cfg.abort(_cfg.StopReason.UNMAPPED_WORKLIST_KIND, f"unmapped bundle kinds: {unk}")


def build_shared_prefix_if_fits(inp: SharedPrefixInputs) -> tuple[str, frozenset[str], bool]:
    hdr = f"=== LEAF SHARED CONTEXT ===\nLeaf: {inp.leaf_id}\nTask document: {inp.task_doc_rel}\nChanged files:"
    parts = [hdr, *(f"- {p}" for p in sorted(inp.changed_files))]
    if inp.verified_tests:
        tj = compact_json({k: list(v) for k, v in sorted(inp.verified_tests.items())})
        parts.append(f"\n=== VERIFIED TEST NODEIDS ===\n{tj}")

    def _diff_key(s: str) -> tuple[bool, str]:
        return (is_test_file(s) or s.lower().startswith("docs/") or s.lower().endswith(".md"), s)

    for p in sorted(inp.file_diffs, key=_diff_key):
        parts.append(f"\n=== FILE DIFF: {p} ===\n{inp.file_diffs[p]}")
    cand = "\n".join(parts)
    used = count_tokens(inp.system_prompt) + count_tokens(cand) + STAGE_PROMPT_HEADROOM_TOKENS
    if used <= inp.prompt_budget:
        return cand, frozenset(inp.file_diffs), bool(inp.verified_tests)
    return "", frozenset(), False


def _git_text(code_root: Path, *args: str) -> str:
    p = _d.git_run(code_root, *args, timeout=60, env={"GIT_DIFF_OPTS": ""})
    if p.returncode != 0:
        err = (p.stderr or p.stdout).decode("utf-8", errors="replace").strip()[:300]
        msg = f"git {' '.join(args[:3])} failed: {err}"
        _cfg.abort(_cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT, msg)
    return p.stdout.decode("utf-8", errors="replace")


def _git_base_blob_text(code_root: Path, ref: str, rel: str) -> str | None:
    p = _d.git_run(code_root, "cat-file", "-p", f"{ref}:{rel}", timeout=60)
    return p.stdout.decode("utf-8", errors="replace") if p.returncode == 0 else None


_STAGE0_DIFF_ARGS: Final[tuple[str, ...]] = (
    "-c",
    "diff.context=3",
    "-c",
    "diff.noprefix=false",
    "--literal-pathspecs",
    *(("--unified=3" if arg == "--unified=0" else arg) for arg in BLOB_DIFF_ARGS),
)


def capture_file_diffs(code_root: Path, base_commit: str) -> tuple[list[str], dict[str, str]]:
    if not (ref := base_commit.strip()):
        _cfg.abort(_cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT, "gitMeta.baseCommit missing")
    t_out = _git_text(code_root, "diff", "--name-only", "-z", ref)
    u_out = _git_text(code_root, "ls-files", "-z", "--others", "--exclude-standard")
    tr = {p for p in t_out.split("\0") if p}
    un = {p for p in u_out.split("\0") if p}
    changed, diffs = sorted(tr | un), {}
    for rel in changed:
        if rel in un:
            base_txt = _git_base_blob_text(code_root, ref, rel) if rel in tr else None
            if (udiff := _bg.read_confined_recreated_diff(code_root, rel, base_txt)) is not None:
                diffs[rel] = udiff
        elif out := _git_text(code_root, *_STAGE0_DIFF_ARGS, ref, "--", rel):
            diffs[rel] = out
    return changed, diffs


def _relocate_bundle_overviews(
    mem: Path, bundle: Mapping[str, Any], *, tx: Any = None
) -> list[str]:
    obs = _d.as_map(bundle.get("obligations"))
    by_sc = _d.as_maps(_d.as_map(obs.get("referenceAnchors")).get("bySidecar"))
    cands = {crel for e in by_sc if (crel := _bg.sidecar_entry_card_rel(e, memory_root=mem))}
    for it in _d.as_maps(obs.get("worklistItems")):
        if it.get("kind") != "onboarding_trace":
            continue
        facts = _d.as_map(it.get("facts"))
        raw_md = _d.sval(facts, "markdown") or _d.sval(facts, "cardPath")
        crel = (
            _r.as_onboarding_rel(raw_md)
            if raw_md
            else _r.trace_subject_to_card_rel(_d.sval(it, "subject"))
        )
        if crel:
            cands.add(crel)
    reloc: list[str] = []
    for rel in sorted(c for c in cands if c and is_overview(c)):
        with contextlib.suppress(ValueError):
            if (tgt := _r.resolve_confined_card_path(mem, rel)).is_file():
                orig = tgt.read_text(encoding="utf-8")
                upd, moved = _r.relocate_overview_r80_7_citations(orig)
                if moved > 0 and upd != orig:
                    write_card_markdown(mem, rel, upd, tx=tx)
                    reloc.append(rel)
    return reloc


def is_test_file(path: str) -> bool:
    low = path.replace("\\", "/").lower()
    nm = Path(low).name
    if not low.endswith(_TEST_EXT):
        return False
    return "/tests/" in f"/{low}" or nm.startswith("test_") or nm.endswith(_TEST_SUF)


def scan_test_files(code_root: Path, paths: Sequence[str]) -> dict[str, list[DiscoveredTest]]:
    out: dict[str, list[DiscoveredTest]] = {}
    for rel in sorted(set(paths)):
        if _bg.inspect_confined_lstat(code_root, rel) is _bg.PathLstatState.REGULAR_FILE:
            src = (code_root / rel).read_text(encoding="utf-8", errors="replace")
            cs = scan_python_tests(rel, src) if rel.endswith(".py") else scan_ts_js_tests(rel, src)
            if cs:
                out[rel] = cs
    return out


def _base_name(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return ""


def _is_python_test_class(node: ast.ClassDef, known_bases: set[str]) -> bool:
    if node.name.startswith("_"):
        return False
    if node.name.startswith("Test") or node.name.endswith(("Test", "Tests", "TestCase")):
        return True
    return any(
        (bn := _base_name(b)) and (bn.endswith(("TestCase", "Tests", "Test")) or bn in known_bases)
        for b in node.bases
    )


def scan_python_tests(rel_path: str, source: str) -> list[DiscoveredTest]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    out: list[DiscoveredTest] = []
    fn_t = (ast.FunctionDef, ast.AsyncFunctionDef)
    known_bases: set[str] = set()
    for n in tree.body:
        if isinstance(n, ast.ClassDef) and any(_base_name(b).endswith("TestCase") for b in n.bases):
            known_bases.add(n.name)
    for n in tree.body:
        if isinstance(n, fn_t) and n.name.startswith("test_"):
            out.append(DiscoveredTest(rel_path, n.name, f"{rel_path}::{n.name}"))
        elif isinstance(n, ast.ClassDef) and _is_python_test_class(n, known_bases):
            for it in n.body:
                if isinstance(it, fn_t) and it.name.startswith("test_"):
                    nm = f"{n.name}::{it.name}"
                    out.append(DiscoveredTest(rel_path, nm, f"{rel_path}::{nm}"))
    return out


def scan_ts_js_tests(rel_path: str, source: str) -> list[DiscoveredTest]:
    lns, stack, raw = source.splitlines(), [], []
    for m in _TS_CALL.finditer(source):
        fn, mod, q = m.group("fn"), m.group("mod") or "", m.group("quote")
        title = m.group("title").replace(r"\'", "'").replace(r"\"", '"')
        st = source.count("\n", 0, m.start()) + 1
        end = _find_call_end_line(lns, st - 1)
        while stack and stack[-1][0] < st:
            stack.pop()
        ex = mod in _EXCLUDED_TS or any(e for _, _, e in stack)
        if fn == "describe":
            stack.append((end, title, ex))
        elif not ex:
            full = " > ".join([*(t for _, t, _ in stack), title])
            raw.append((full, st, end, mod == ".each" or (q == "`" and "${" in title)))
    cnt: dict[str, int] = {}
    for full, *_ in raw:
        cnt[full] = cnt.get(full, 0) + 1
    out: list[DiscoveredTest] = []
    for f, s, e, nr in raw:
        nid = f"{rel_path}::lines {s}-{e}" if nr or cnt[f] > 1 else f"{rel_path}::{f}"
        out.append(DiscoveredTest(rel_path, f, nid))
    return out


def _find_call_end_line(lns: list[str], start_idx: int) -> int:
    depth, in_str, esc, seen = 0, None, False, False
    for idx in range(start_idx, len(lns)):
        for ch in lns[idx]:
            if esc:
                esc = False
            elif in_str is not None:
                esc, in_str = (ch == "\\"), (None if ch == in_str else in_str)
            elif ch in ("'", '"', "`"):
                in_str = ch
            elif ch == "(":
                depth, seen = depth + 1, True
            elif ch == ")":
                depth -= 1
                if seen and depth <= 0:
                    return idx + 1
    return start_idx + 1
