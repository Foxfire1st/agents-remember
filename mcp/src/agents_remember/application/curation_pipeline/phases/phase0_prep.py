"""Phase 0: prove the registry, repair citations once, build the bundle, and read the leaf.

The phase is deterministic: it verifies the worklist vocabulary the in-process registry carries,
runs one canonical citation fix, builds the curation bundle through the application route, reads
the code diff between the recorded base and the candidate, discovers the changed tests, and
builds the bounded shared prefix every later call reuses.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents_remember.application.knowledge_worklist.registry import ITEM_KINDS

from ..ar_bridge import REQUIRED_TOOL_PROPERTIES, InProcessARBridge, leaf_document_ref
from ..config import (
    GEN_FILE_SUMMARY_TOKEN_CAP,
    LEAF_SHARED_PREFIX_TOKEN_CAP,
    LOCKFILE_SUMMARY_TOKEN_CAP,
    SUPPORTED_ITEM_KINDS,
    HarnessAbort,
    PipelineConfig,
    StopReason,
)
from ..model_calls import PipelineModelClient, PromptTokenGate
from ..prompts import (
    build_static_system_prompt,
    load_verbatim_skill_docs,
    resolve_pinned_skill_root,
)
from ..test_scan import DiscoveredTest, is_test_file, scan_test_files

_MANIFEST_BASENAMES = frozenset(
    {
        "package.json",
        "pyproject.toml",
        "cargo.toml",
        "go.mod",
        "gemfile",
        "composer.json",
        "requirements.txt",
        "requirements-dev.txt",
        "makefile",
        "cmakelists.txt",
        "setup.py",
        "setup.cfg",
        "tsconfig.json",
    }
)
_LOCKFILE_BASENAMES = frozenset(
    {
        "package-lock.json",
        "npm-shrinkwrap.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "uv.lock",
        "cargo.lock",
        "poetry.lock",
        "go.sum",
        "gemfile.lock",
        "composer.lock",
        "pipfile.lock",
        "bun.lock",
        "bun.lockb",
        "flake.lock",
        "podfile.lock",
        "packages.lock.json",
    }
)
_GENERATED_SUFFIXES = (".min.js", ".min.css", ".map", ".svg")
_GENERATED_SEGMENTS = frozenset(
    {"dist", "vendor", "vendors", "kit", "kits", "third_party", "node_modules"}
)
_HANDWRITTEN_SUFFIXES = frozenset(
    {
        ".py",
        ".pyi",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".rs",
        ".go",
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
        ".cu",
        ".cuh",
        ".hip",
        ".java",
        ".kt",
        ".rb",
        ".php",
        ".swift",
        ".cs",
        ".sh",
        ".bash",
        ".zsh",
        ".ps1",
        ".md",
        ".mdx",
        ".rst",
    }
)


@dataclass
class Phase0State:
    """Deterministic Phase 0 outputs handed into Phases 1-5."""

    leaf_id: str
    task_doc_ref: dict[str, str]
    task_doc_rel_str: str
    base_commit: str
    skill_docs: dict[str, str]
    static_system_prompt: str
    initial_bundle: dict[str, Any]
    post_fix_bundle: dict[str, Any]
    pass1_repairs_count: int
    pass1_citation_fix: dict[str, Any]
    file_diffs: dict[str, str]
    changed_files: list[str]
    discovered_tests: dict[str, list[DiscoveredTest]]
    verified_test_nodeids: dict[str, list[str]]
    t_prep_s: float
    extra_meta: dict[str, Any] = field(default_factory=dict)
    summarized_files: dict[str, dict[str, Any]] = field(default_factory=dict)
    leaf_shared_prefix: str | None = None
    leaf_shared_diff_files: frozenset[str] = field(default_factory=frozenset)
    leaf_shared_has_verified_tests: bool = False
    leaf_shared_prefix_tokens: int = 0


@dataclass(frozen=True, slots=True)
class LeafPrefixSpec:
    """Typed inputs for building the bounded leaf-level shared prompt prefix."""

    leaf_id: str
    task_doc_rel_str: str
    changed_files: Sequence[str]
    file_diffs: Mapping[str, str]
    verified_test_nodeids: Mapping[str, list[str]]
    max_tokens: int = LEAF_SHARED_PREFIX_TOKEN_CAP


def run_phase0(
    cfg: PipelineConfig,
    bridge: InProcessARBridge,
    llm: PipelineModelClient,
    *,
    token_gate: PromptTokenGate | None = None,
) -> Phase0State:
    """Execute Phase 0 end to end."""

    started = time.perf_counter()
    gate = token_gate or llm.token_gate
    _verify_registry_and_routes(bridge)
    skill_docs = load_verbatim_skill_docs(resolve_pinned_skill_root(cfg.pinned_skill_root))
    citation_fix = _run_pass1_citation_fix(cfg, bridge)
    post_fix_bundle = load_bundle_json(
        bridge.knowledge_read(
            view="curation_bundle",
            contractPath=str(cfg.contract_path),
            memoryRoot=str(cfg.memory_root),
        )
    )
    validate_all_worklist_kinds_mapped(post_fix_bundle)
    base_commit = str((post_fix_bundle.get("gitMeta") or {}).get("baseCommit") or "")
    changed_files, raw_diffs = capture_file_diffs(cfg.code_root, base_commit)
    file_diffs, summarized = summarize_oversized_diffs(cfg.code_root, raw_diffs, gate)
    discovered = scan_test_files(
        cfg.code_root, _collect_test_candidates(changed_files, post_fix_bundle)
    )
    verified = {path: [test.nodeid for test in tests] for path, tests in discovered.items()}
    leaf_id, task_ref = contract_metadata(bridge, cfg)
    state = Phase0State(
        leaf_id=leaf_id,
        task_doc_ref=task_ref,
        task_doc_rel_str=task_ref.get("path", ""),
        base_commit=base_commit,
        skill_docs=skill_docs,
        static_system_prompt=build_static_system_prompt(skill_docs),
        initial_bundle={},
        post_fix_bundle=post_fix_bundle,
        pass1_repairs_count=int(citation_fix.get("rewrittenCount") or 0),
        pass1_citation_fix=citation_fix,
        file_diffs=file_diffs,
        changed_files=changed_files,
        discovered_tests=discovered,
        verified_test_nodeids=verified,
        t_prep_s=round(time.perf_counter() - started, 3),
        summarized_files=summarized,
    )
    if cfg.llm.pin_leaf_prefix:
        attach_leaf_shared_prefix(
            state,
            gate,
            max_tokens=cfg.llm.leaf_shared_prefix_token_cap,
        )
    return state


def _run_pass1_citation_fix(cfg: PipelineConfig, bridge: InProcessARBridge) -> dict[str, Any]:
    citation_fix = bridge.citation_fix(
        repo_id=cfg.ar.repo_id,
        contract_path=str(cfg.contract_path),
        dry_run=False,
    )
    if not citation_fix.get("ok"):
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"the initial citation fix refused: {json.dumps(citation_fix)[:400]}",
        )
    return citation_fix


def _collect_test_candidates(changed_files: Sequence[str], bundle: dict[str, Any]) -> list[str]:
    candidates = {path for path in changed_files if is_test_file(path)}
    for item in bundle.get("linkedItems") or ():
        for anchor in item.get("anchors") or ():
            path = str(anchor.get("path") or "")
            if path and is_test_file(path):
                candidates.add(path)
    return sorted(candidates)


def _verify_registry_and_routes(bridge: InProcessARBridge) -> None:
    registered = set(ITEM_KINDS)
    expected = set(SUPPORTED_ITEM_KINDS)
    if registered != expected:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            "the worklist registry does not carry the exact kinds this pipeline routes: "
            f"missing={sorted(expected - registered)} extra={sorted(registered - expected)}",
        )
    actual = bridge.list_tool_schemas()
    for name, properties in sorted(REQUIRED_TOOL_PROPERTIES.items()):
        if name not in actual:
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"the in-process bridge does not expose the required route {name!r}",
            )
        missing = sorted(properties - actual[name])
        if missing:
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"the in-process route {name!r} lost the properties this pipeline sends: {missing}",
            )


def contract_metadata(bridge: InProcessARBridge, cfg: PipelineConfig) -> tuple[str, dict[str, str]]:
    """The leaf id and the canonical task document reference for the run."""

    contract = bridge.contract
    path = leaf_document_ref(contract)
    if path is None:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"the leaf document for {contract.leaf_id!r} is not under {contract.task_root}",
        )
    return str(contract.leaf_id or ""), {"repository": cfg.ar.repo_id, "path": path}


def load_bundle_json(reply: dict[str, Any]) -> dict[str, Any]:
    """Load the lossless JSON file the in-process bundle route wrote."""

    if not reply.get("ok") or reply.get("state") == "refused":
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"the curation bundle refused: {json.dumps(reply)[:500]}",
        )
    report_path = reply.get("report") or (reply.get("payload") or {}).get("report")
    if not isinstance(report_path, str) or not Path(report_path).is_file():
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"the curation bundle returned no readable report path: {report_path!r}",
        )
    document = json.loads(Path(report_path).read_text(encoding="utf-8"))
    if document.get("state") != "complete":
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"the curation bundle is incomplete: {json.dumps(document.get('incomplete'))[:400]}",
        )
    return document


def _run_git_lines(code_root: Path, args: list[str], error_label: str) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(code_root), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"{error_label} failed in {code_root}: {result.stderr.strip()[:300]}",
        )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def capture_file_diffs(code_root: Path, base_commit: str) -> tuple[list[str], dict[str, str]]:
    """Capture changed files and their unified diffs between the recorded base and the tip."""

    if not base_commit:
        raise HarnessAbort(StopReason.SCHEMA_OR_REGISTRY_DRIFT, "the bundle names no base commit")
    tracked = _run_git_lines(code_root, ["diff", "--name-only", base_commit], "git diff")
    untracked = _run_git_lines(
        code_root, ["ls-files", "--others", "--exclude-standard"], "git ls-files"
    )
    changed = sorted(set(tracked) | set(untracked))
    diffs: dict[str, str] = {}
    for rel_path in changed:
        diff = _diff_one_file(code_root, base_commit, rel_path)
        if diff is not None:
            diffs[rel_path] = diff
    return changed, diffs


def _diff_one_file(code_root: Path, base_commit: str, rel_path: str) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(code_root), "diff", "--unified=3", base_commit, "--", rel_path],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"git diff failed for {rel_path}: {result.stderr.strip()[:300]}",
        )
    if result.stdout.strip():
        return result.stdout
    full = code_root / rel_path
    if not full.is_file():
        return None
    try:
        content = full.read_text(encoding="utf-8", errors="replace")
    except OSError:
        content = "<binary or unreadable>"
    return f"--- /dev/null\n+++ b/{rel_path}\n{content}"


def classify_file(rel_path: str, raw_diff: str) -> str:
    """Classify a changed file for the oversized-diff summarizer."""

    del raw_diff
    normalized = rel_path.replace("\\", "/").lstrip("/")
    name = Path(normalized).name.lower()
    if name in _MANIFEST_BASENAMES:
        return "manifest"
    if name in _LOCKFILE_BASENAMES:
        return "lockfile"
    if _is_generated_asset(normalized, name):
        return "generated"
    if is_test_file(normalized) or Path(name).suffix.lower() in _HANDWRITTEN_SUFFIXES:
        return "code_or_text"
    return "data_blob"


def _is_generated_asset(normalized: str, name: str) -> bool:
    if any(name.endswith(suffix) for suffix in _GENERATED_SUFFIXES):
        return True
    if is_test_file(normalized):
        return False
    extension = Path(name).suffix.lower()
    segments = {segment.lower() for segment in Path(normalized).parts[:-1]}
    return extension in (".js", ".mjs", ".cjs", ".css") and bool(segments & _GENERATED_SEGMENTS)


def summarize_oversized_diffs(
    code_root: Path,
    raw_diffs: dict[str, str],
    token_gate: PromptTokenGate,
) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """Replace an oversized generated or lockfile diff with a bounded, honest summary."""

    diffs: dict[str, str] = {}
    summarized: dict[str, dict[str, Any]] = {}
    for rel_path, text in raw_diffs.items():
        classification = classify_file(rel_path, text)
        tokens = token_gate.count_text(text).tokens
        if classification in ("lockfile", "generated", "data_blob") and tokens > 16_000:
            cap = (
                LOCKFILE_SUMMARY_TOKEN_CAP
                if classification == "lockfile"
                else GEN_FILE_SUMMARY_TOKEN_CAP
            )
            diffs[rel_path] = _bounded_summary(rel_path, text, classification, token_gate, cap)
            summarized[rel_path] = {
                "classification": classification,
                "rawTokens": tokens,
                "summaryTokens": token_gate.count_text(diffs[rel_path]).tokens,
            }
            continue
        diffs[rel_path] = text
    del code_root
    return diffs, summarized


def _bounded_summary(
    rel_path: str, raw_diff: str, classification: str, token_gate: PromptTokenGate, max_tokens: int
) -> str:
    lines = raw_diff.splitlines()
    header = [
        f"--- a/{rel_path}",
        f"+++ b/{rel_path}",
        f"# deterministic summary of a {classification} diff; the raw body was "
        f"{token_gate.count_text(raw_diff).tokens} tokens and is omitted from this call",
    ]
    budget = max(200, max_tokens)
    body: list[str] = []
    for line in lines:
        candidate = "\n".join(header + body + [line]) + "\n"
        if token_gate.count_text(candidate).tokens > budget:
            break
        body.append(line)
    omitted = len(lines) - len(body)
    if omitted:
        body.append(f"... ({omitted} line(s) omitted to honor the {max_tokens}-token summary cap)")
    return "\n".join(header + body) + "\n"


def _iter_bundle_worklist_kinds(bundle: dict[str, Any]) -> list[str]:
    kinds: list[str] = []
    for key in ("linkedItems", "unexplainedHunks"):
        for item in bundle.get(key) or ():
            kind = str(item.get("worklistItemKind") or "")
            if kind:
                kinds.append(kind)
    obligations = bundle.get("obligations") or {}
    for item in obligations.get("worklistItems") or ():
        kind = str(item.get("kind") or "")
        if kind:
            kinds.append(kind)
    kinds.extend(str(kind) for kind in obligations.get("worklistCountsByKind") or {})
    return kinds


def validate_all_worklist_kinds_mapped(bundle: dict[str, Any]) -> None:
    """Assert every worklist item kind present in the bundle is routed."""

    for kind in _iter_bundle_worklist_kinds(bundle):
        route_worklist_kind(kind)


def route_worklist_kind(kind: str) -> str:
    """Return the phase that owns one item kind, refusing an unmapped kind."""

    phase = SUPPORTED_ITEM_KINDS.get(kind)
    if phase is None:
        raise HarnessAbort(
            StopReason.UNMAPPED_WORKLIST_KIND,
            f"the worklist carries item kind {kind!r}, which this pipeline does not route",
        )
    return phase


def attach_leaf_shared_prefix(
    state: Phase0State,
    token_gate: PromptTokenGate,
    *,
    max_tokens: int = LEAF_SHARED_PREFIX_TOKEN_CAP,
) -> Phase0State:
    """Attach the bounded 2-tier shared leaf prefix to the state."""

    spec = LeafPrefixSpec(
        leaf_id=state.leaf_id,
        task_doc_rel_str=state.task_doc_rel_str,
        changed_files=state.changed_files,
        file_diffs=state.file_diffs,
        verified_test_nodeids=state.verified_test_nodeids,
        max_tokens=max_tokens,
    )
    prefix, shared_files, has_tests, tokens = build_leaf_shared_prefix(spec, token_gate)
    state.leaf_shared_prefix = prefix
    state.leaf_shared_diff_files = shared_files
    state.leaf_shared_has_verified_tests = has_tests
    state.leaf_shared_prefix_tokens = tokens
    return state


def build_leaf_shared_prefix(
    spec: LeafPrefixSpec, token_gate: PromptTokenGate
) -> tuple[str | None, frozenset[str], bool, int]:
    """Build the stable shared context: leaf identity, changed files, diffs and tests."""

    parts = [
        "=== LEAF SHARED CONTEXT ===",
        f"Leaf: {spec.leaf_id}",
        f"Task document: {spec.task_doc_rel_str}",
        "Changed files:",
        *[f"- {path}" for path in spec.changed_files],
    ]
    shared_files: set[str] = set()
    for path in sorted(spec.file_diffs):
        block = f"\n=== FILE DIFF: {path} ===\n{spec.file_diffs[path]}"
        if token_gate.count_text("\n".join(parts) + block).tokens > spec.max_tokens:
            continue
        parts.append(block)
        shared_files.add(path)
    has_tests = _append_verified_tests_if_fit(parts, spec, token_gate)
    text = "\n".join(parts)
    return text, frozenset(shared_files), has_tests, token_gate.count_text(text).tokens


def _append_verified_tests_if_fit(
    parts: list[str], spec: LeafPrefixSpec, token_gate: PromptTokenGate
) -> bool:
    if not spec.verified_test_nodeids:
        return False
    block = "\n=== VERIFIED TIP-C TEST NODEIDS ===\n" + json.dumps(spec.verified_test_nodeids)
    if token_gate.count_text("\n".join(parts) + block).tokens > spec.max_tokens:
        return False
    parts.append(block)
    return True


__all__ = [
    "LeafPrefixSpec",
    "Phase0State",
    "attach_leaf_shared_prefix",
    "build_leaf_shared_prefix",
    "capture_file_diffs",
    "classify_file",
    "contract_metadata",
    "load_bundle_json",
    "route_worklist_kind",
    "run_phase0",
    "summarize_oversized_diffs",
    "validate_all_worklist_kinds_mapped",
]
