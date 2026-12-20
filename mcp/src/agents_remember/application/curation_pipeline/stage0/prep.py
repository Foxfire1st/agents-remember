"""Stage 0: deterministic AR prep, exact verbatim diffs, test discovery, and shared-prefix sizing.

Zero LLM calls happen here. Stage 0 verifies all 15 AR worklist item kinds are mapped, runs
Pass-1 ``citation_fix`` and ``route_index_refresh``, builds the curation bundle in-process,
captures exact verbatim per-file diffs (never truncating them), scans verified Python and TS/JS
test nodeids, relocates any R80.7 overview violations, and decides whether the full leaf diffs
fit into a cached ``shared_prefix`` without squeezing stage prompts.
"""

from __future__ import annotations

import ast
import re
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from agents_remember.application.curation_pipeline.backends.token_gate import count_tokens
from agents_remember.memory_quality.knowledge_validator.rules_overviews import is_overview

from ..ar_bridge import InProcessARBridge, leaf_document_ref, registered_item_kinds
from ..card_editor import relocate_overview_r80_7_citations, resolve_confined_card_path
from ..config import SUPPORTED_ITEM_KINDS, HarnessAbort, PipelineConfig, StopReason
from ..prompts import compact_json

#: Minimum room reserved for per-stage prompt content when deciding to attach ``shared_prefix``.
STAGE_PROMPT_HEADROOM_TOKENS: Final[int] = 8_192

_PY_TEST = re.compile(r"test_.*")
_TS_CALL = re.compile(
    r"""^[ \t]*(?P<fn>describe|it|test)(?P<mod>\.(?:only|concurrent|each|skip|todo|skipIf|runIf|fails))?(?:\s*\([^)]*\))?\s*\(\s*(?P<quote>['"`])(?P<title>(?:\\.|(?!(?P=quote)).)*)(?P=quote)""",
    re.MULTILINE,
)
_EXCLUDED_TS_MODS = frozenset({".skip", ".todo", ".skipIf", ".runIf", ".fails"})


@dataclass(frozen=True, slots=True)
class DiscoveredTest:
    """One active test case discovered in a changed or referenced test file."""

    path: str
    name: str
    nodeid: str


@dataclass
class Stage0State:
    """Deterministic Stage 0 outputs passed into Stages 1-3."""

    leaf_id: str
    task_doc_rel_str: str
    base_commit: str
    bundle: dict[str, Any]
    pass1_citation_fix: dict[str, Any]
    file_diffs: dict[str, str]
    changed_files: list[str]
    verified_test_nodeids: dict[str, list[str]]
    shared_prefix: str = ""
    shared_diff_files: frozenset[str] = field(default_factory=frozenset)
    shared_has_verified_tests: bool = False
    r80_7_relocated_cards: list[str] = field(default_factory=list)
    elapsed_seconds: float = 0.0


def run_stage0(
    cfg: PipelineConfig,
    bridge: InProcessARBridge,
    *,
    system_prompt: str,
    prompt_budget: int,
) -> Stage0State:
    """Execute Stage 0 deterministically with zero LLM calls."""
    started = time.perf_counter()
    verify_registry_kinds()
    pass1_fix = bridge.citation_fix(dry_run=False)
    bridge.route_index_refresh(dry_run=False)
    bundle = bridge.build_bundle()
    validate_bundle_worklist_kinds(bundle)
    relocated = _relocate_bundle_overviews(cfg.memory_root, bundle)
    if relocated:
        reloc_reply = bridge.citation_fix(
            documents=[p.removeprefix("onboarding/") for p in relocated], dry_run=False
        )
        if not reloc_reply.get("ok"):
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"Stage 0 overview citation_fix failed for {relocated}: {reloc_reply}",
            )
        bundle = bridge.build_bundle()
        validate_bundle_worklist_kinds(bundle)
    base_commit = str((bundle.get("gitMeta") or {}).get("baseCommit") or "")
    changed_files, file_diffs = capture_file_diffs(cfg.code_root, base_commit)
    test_candidates = _collect_test_candidates(changed_files, bundle)
    verified_tests = {
        path: [case.nodeid for case in cases]
        for path, cases in scan_test_files(cfg.code_root, test_candidates).items()
    }
    leaf_id = str(bridge.contract.leaf_id or "")
    task_doc_rel = leaf_document_ref(bridge.contract) or ""
    shared_prefix, shared_files, has_tests = build_shared_prefix_if_fits(
        SharedPrefixInputs(
            leaf_id=leaf_id,
            task_doc_rel=task_doc_rel,
            changed_files=changed_files,
            file_diffs=file_diffs,
            verified_tests=verified_tests,
            system_prompt=system_prompt,
            prompt_budget=prompt_budget,
        )
    )
    return Stage0State(
        leaf_id=leaf_id,
        task_doc_rel_str=task_doc_rel,
        base_commit=base_commit,
        bundle=bundle,
        pass1_citation_fix=pass1_fix,
        file_diffs=file_diffs,
        changed_files=changed_files,
        verified_test_nodeids=verified_tests,
        shared_prefix=shared_prefix,
        shared_diff_files=shared_files,
        shared_has_verified_tests=has_tests,
        r80_7_relocated_cards=relocated,
        elapsed_seconds=round(time.perf_counter() - started, 3),
    )


def verify_registry_kinds() -> None:
    """Fail closed if AR registers any worklist kind not mapped in ``SUPPORTED_ITEM_KINDS``."""
    registered = registered_item_kinds()
    unmapped = sorted(registered - set(SUPPORTED_ITEM_KINDS))
    if unmapped:
        raise HarnessAbort(
            StopReason.UNMAPPED_WORKLIST_KIND,
            f"AR registry declares unmapped worklist item kinds: {unmapped}",
        )


def validate_bundle_worklist_kinds(bundle: Mapping[str, Any]) -> None:
    """Fail closed if a curation bundle contains any unmapped worklist kind."""
    raw_obs = bundle.get("obligations")
    obligations: Mapping[str, Any] = raw_obs if isinstance(raw_obs, Mapping) else {}
    unknown = sorted(
        {
            str(item.get("kind") or "")
            for item in (obligations.get("worklistItems") or ())
            if isinstance(item, Mapping) and str(item.get("kind") or "") not in SUPPORTED_ITEM_KINDS
        }
    )
    if unknown:
        raise HarnessAbort(
            StopReason.UNMAPPED_WORKLIST_KIND,
            f"curation bundle contains unmapped worklist item kinds: {unknown}",
        )


@dataclass(frozen=True, slots=True)
class SharedPrefixInputs:
    """Inputs for deciding whether to attach the full leaf diff as ``shared_prefix``."""

    leaf_id: str
    task_doc_rel: str
    changed_files: Sequence[str]
    file_diffs: Mapping[str, str]
    verified_tests: Mapping[str, Sequence[str]]
    system_prompt: str
    prompt_budget: int


def build_shared_prefix_if_fits(
    inputs: SharedPrefixInputs,
) -> tuple[str, frozenset[str], bool]:
    """Attach ALL verbatim leaf diffs as ``shared_prefix`` iff room remains; never truncate."""
    parts = [
        "=== LEAF SHARED CONTEXT ===",
        f"Leaf: {inputs.leaf_id}",
        f"Task document: {inputs.task_doc_rel}",
        "Changed files:",
        *[f"- {path}" for path in sorted(inputs.changed_files)],
    ]
    if inputs.verified_tests:
        parts.append(
            "\n=== VERIFIED TEST NODEIDS ===\n"
            + compact_json({k: list(v) for k, v in sorted(inputs.verified_tests.items())})
        )
    for path in sorted(inputs.file_diffs, key=_prefix_file_priority):
        parts.append(f"\n=== FILE DIFF: {path} ===\n{inputs.file_diffs[path]}")
    candidate = "\n".join(parts)
    sys_tokens = count_tokens(inputs.system_prompt)
    prefix_tokens = count_tokens(candidate)
    if sys_tokens + prefix_tokens + STAGE_PROMPT_HEADROOM_TOKENS <= inputs.prompt_budget:
        return candidate, frozenset(inputs.file_diffs), bool(inputs.verified_tests)
    return "", frozenset(), False


def _prefix_file_priority(path: str) -> tuple[int, str]:
    low = path.lower()
    if is_test_file(path) or low.startswith("docs/") or low.endswith(".md"):
        return (1, path)
    return (0, path)


def _run_git_checked(code_root: Path, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", "-C", str(code_root), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"git {' '.join(args[:3])} failed (rc={proc.returncode}): {detail}",
        )
    return proc.stdout


def capture_file_diffs(code_root: Path, base_commit: str) -> tuple[list[str], dict[str, str]]:
    """Capture exact verbatim per-file unified diffs from ``base_commit``; fail closed on errors."""
    ref = base_commit.strip()
    if not ref:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            "curation bundle gitMeta.baseCommit is missing or empty; refusing to fall back to HEAD",
        )
    names_out = _run_git_checked(code_root, ["diff", "--name-only", ref])
    untracked_out = _run_git_checked(code_root, ["ls-files", "--others", "--exclude-standard"])
    tracked_names = [line.strip() for line in names_out.splitlines() if line.strip()]
    untracked_names = [line.strip() for line in untracked_out.splitlines() if line.strip()]
    changed = sorted(set(tracked_names) | set(untracked_names))
    diffs: dict[str, str] = {}
    for rel in changed:
        if rel in untracked_names and rel not in tracked_names:
            target = code_root / rel
            if target.is_file():
                text = target.read_text(encoding="utf-8", errors="replace")
                diffs[rel] = "\n".join(
                    ["--- /dev/null", f"+++ b/{rel}", *[f"+{line}" for line in text.splitlines()]]
                )
            continue
        diff_out = _run_git_checked(code_root, ["diff", "--no-color", ref, "--", rel])
        if diff_out:
            diffs[rel] = diff_out
    return changed, diffs


def _as_onboarding_rel(doc: str) -> str:
    cleaned = doc.strip().lstrip("/")
    if not cleaned:
        return ""
    return cleaned if cleaned.startswith("onboarding/") else f"onboarding/{cleaned}"


def _collect_overview_candidates(bundle: Mapping[str, Any]) -> list[str]:
    candidates: set[str] = set()
    raw_obs = bundle.get("obligations")
    obligations: Mapping[str, Any] = raw_obs if isinstance(raw_obs, Mapping) else {}
    raw_refs = obligations.get("referenceAnchors")
    ref_anchors: Mapping[str, Any] = raw_refs if isinstance(raw_refs, Mapping) else {}
    for entry in ref_anchors.get("bySidecar") or ():
        if isinstance(entry, Mapping) and entry.get("document"):
            candidates.add(_as_onboarding_rel(str(entry["document"])))
    for item in obligations.get("worklistItems") or ():
        if isinstance(item, Mapping) and item.get("kind") == "onboarding_trace":
            raw_facts = item.get("facts")
            facts: Mapping[str, Any] = raw_facts if isinstance(raw_facts, Mapping) else {}
            if facts.get("cardPath"):
                candidates.add(_as_onboarding_rel(str(facts["cardPath"])))
    return sorted(c for c in candidates if c and is_overview(c))


def _relocate_bundle_overviews(memory_root: Path, bundle: Mapping[str, Any]) -> list[str]:
    relocated: list[str] = []
    for card_rel in _collect_overview_candidates(bundle):
        try:
            target = resolve_confined_card_path(memory_root, card_rel)
        except ValueError:
            continue
        if not target.is_file():
            continue
        original = target.read_text(encoding="utf-8")
        updated, moved = relocate_overview_r80_7_citations(original)
        if moved > 0 and updated != original:
            target.write_text(updated, encoding="utf-8")
            relocated.append(card_rel)
    return relocated


def is_test_file(path: str) -> bool:
    """Whether ``path`` names a Python, TypeScript, or JavaScript test file."""
    low = path.replace("\\", "/").lower()
    name = Path(low).name
    if not low.endswith((".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
        return False
    return (
        "/tests/" in f"/{low}"
        or name.startswith("test_")
        or name.endswith(
            ("_test.py", "_test.ts", ".test.ts", ".test.tsx", ".test.js", ".spec.ts", ".spec.js")
        )
    )


def _collect_test_candidates(changed_files: Sequence[str], bundle: Mapping[str, Any]) -> list[str]:
    found = {p for p in changed_files if is_test_file(p)}
    for entry in bundle.get("proofChanges") or ():
        if isinstance(entry, Mapping) and entry.get("path"):
            p = str(entry["path"])
            if is_test_file(p):
                found.add(p)
    return sorted(found)


def scan_test_files(code_root: Path, paths: Sequence[str]) -> dict[str, list[DiscoveredTest]]:
    """Scan Python and TS/JS test files for active verified test nodeids."""
    discovered: dict[str, list[DiscoveredTest]] = {}
    for rel in sorted(set(paths)):
        target = code_root / rel
        if not target.is_file():
            continue
        source = target.read_text(encoding="utf-8", errors="replace")
        cases = (
            scan_python_tests(rel, source) if rel.endswith(".py") else scan_ts_js_tests(rel, source)
        )
        if cases:
            discovered[rel] = cases
    return discovered


def scan_python_tests(rel_path: str, source: str) -> list[DiscoveredTest]:
    """Extract top-level and class-method ``test_*`` nodeids via Python's AST."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found: list[DiscoveredTest] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _PY_TEST.fullmatch(
            node.name
        ):
            found.append(DiscoveredTest(rel_path, node.name, f"{rel_path}::{node.name}"))
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and _PY_TEST.fullmatch(
                    item.name
                ):
                    name = f"{node.name}::{item.name}"
                    found.append(DiscoveredTest(rel_path, name, f"{rel_path}::{name}"))
    return found


def scan_ts_js_tests(rel_path: str, source: str) -> list[DiscoveredTest]:
    """Extract active ``describe``/``it``/``test`` cases (excluding skipped/todo modifiers)."""
    lines = source.splitlines()
    describe_stack: list[tuple[int, str, bool]] = []
    raw_cases: list[tuple[str, int, int, bool]] = []
    for match in _TS_CALL.finditer(source):
        fn = match.group("fn")
        mod = match.group("mod") or ""
        quote = match.group("quote")
        title = match.group("title").replace(r"\'", "'").replace(r"\"", '"')
        start_line = source.count("\n", 0, match.start()) + 1
        end_line = _find_call_end_line(lines, start_line - 1)
        while describe_stack and describe_stack[-1][0] < start_line:
            describe_stack.pop()
        excluded = mod in _EXCLUDED_TS_MODS or any(ex for _, _, ex in describe_stack)
        if fn == "describe":
            describe_stack.append((end_line, title, excluded))
            continue
        if excluded:
            continue
        full_title = " > ".join([*[t for _, t, _ in describe_stack], title])
        need_range = mod == ".each" or (quote == "`" and "${" in title)
        raw_cases.append((full_title, start_line, end_line, need_range))
    counts: dict[str, int] = {}
    for full_title, *_ in raw_cases:
        counts[full_title] = counts.get(full_title, 0) + 1
    return [
        DiscoveredTest(
            path=rel_path,
            name=full_title,
            nodeid=(
                f"{rel_path}::lines {start_line}-{end_line}"
                if need_range or counts[full_title] > 1
                else f"{rel_path}::{full_title}"
            ),
        )
        for full_title, start_line, end_line, need_range in raw_cases
    ]


def _find_call_end_line(lines: list[str], start_idx: int) -> int:
    depth = 0
    in_str: str | None = None
    escaped = False
    seen_open = False
    for idx in range(start_idx, len(lines)):
        for ch in lines[idx]:
            if escaped:
                escaped = False
            elif in_str is not None:
                escaped = ch == "\\"
                if ch == in_str:
                    in_str = None
            elif ch in ("'", '"', "`"):
                in_str = ch
            elif ch == "(":
                depth += 1
                seen_open = True
            elif ch == ")":
                depth -= 1
                if seen_open and depth <= 0:
                    return idx + 1
    return start_idx + 1


__all__ = [
    "STAGE_PROMPT_HEADROOM_TOKENS",
    "DiscoveredTest",
    "SharedPrefixInputs",
    "Stage0State",
    "build_shared_prefix_if_fits",
    "capture_file_diffs",
    "is_test_file",
    "run_stage0",
    "scan_python_tests",
    "scan_test_files",
    "scan_ts_js_tests",
    "validate_bundle_worklist_kinds",
    "verify_registry_kinds",
]
