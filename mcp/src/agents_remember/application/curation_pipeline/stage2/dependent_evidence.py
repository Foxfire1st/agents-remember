"""Fail-closed Git diff, sparse-checkout, and confined-lstat evidence for Stage 2B dependents."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from agents_remember.application.knowledge_worklist.recorded_base import recorded_memory_base
from agents_remember.application.worktree_code_state import WorktreeCaptureError, observed_code_tree
from agents_remember.errors import AgentsRememberError
from agents_remember.kernel.git_command import GitRunnerOptions, run_git
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

from .. import config as _cfg
from .. import draft as _d
from ..stage1.targets import PathLstatState, inspect_confined_lstat
from .dependent_removal import (
    DependentRemovalBounds,
    DocumentState,
    deferral_record_allows_lift,
    draft_touches_dependent_or_remove,
    item_document_state,
    merge_obligation_deferrals,
    validate_blocking_deferral_reply,
    validate_outgoing_draft_dependent_removals,
)

__all__ = [
    "CodeDeletionEvidence",
    "DependentWorkspaceInputs",
    "authorized_deleted_dependent_ids",
    "classify_dependent_document",
    "collect_dependent_candidates",
    "deferral_record_allows_lift",
    "guard_outgoing_draft_dependent_removals",
    "scan_code_deletion_evidence",
    "stage3_dep_removal_bounds",
    "validate_blocking_deferral_reply",
    "verify_dependent_removal_authority",
]

_REGULAR_GIT_MODES: Final[frozenset[str]] = frozenset({"100644", "100755"})
_EMPTY_FS: Final[frozenset[str]] = frozenset()
_FORBIDDEN_DIFF_PREFIXES: Final[tuple[str, ...]] = (
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "new file mode ",
    "new mode 120000",
    "deleted file mode 120000",
    "deleted file mode 160000",
)


@dataclass(frozen=True, slots=True)
class DependentWorkspaceInputs:
    """Bundled code/memory roots and diff metadata for deletion verification."""

    code_root: Path
    memory_root: Path
    base_commit: str
    file_diffs: Mapping[str, str]
    bundle: Mapping[str, Any] | None = None
    changed_files: Sequence[str] = ()
    contract: WorktreeContract | None = None
    contract_path: Path | None = None


@dataclass(frozen=True, slots=True)
class CodeDeletionEvidence:
    """Single-pass Git diff, sparse-checkout, and Stage 0 diff evidence for dependent deletion."""

    has_git: bool
    git_diff_checked: bool
    git_unreadable: bool
    git_deleted_paths: frozenset[str]
    git_renamed_map: Mapping[str, str]
    git_renamed_paths: frozenset[str]
    git_non_deleted_paths: frozenset[str]
    sparse_skip_paths: frozenset[str]
    diff_forbid_paths: frozenset[str]


def _diff_forbids_deletion(diff_text: str) -> bool:
    return any(ln.startswith(_FORBIDDEN_DIFF_PREFIXES) for ln in diff_text.splitlines())


def _parse_diff_tree_entries(
    stdout: str,
) -> tuple[frozenset[str], dict[str, str], frozenset[str], frozenset[str]]:
    toks = stdout.split("\0")
    deleted, ren_map, ren_paths, non_del, i = (
        set[str](),
        dict[str, str](),
        set[str](),
        set[str](),
        0,
    )
    while i < len(toks):
        hdr, i = toks[i], i + 1
        if not hdr.startswith(":"):
            continue
        parts = hdr[1:].split(" ")
        if len(parts) < 5:
            continue
        old_mode, st = parts[0], parts[4]
        if st.startswith(("R", "C")):
            if i + 1 < len(toks):
                old_p, new_p = toks[i].lstrip("/"), toks[i + 1].lstrip("/")
                if st.startswith("R") and old_p and new_p:
                    ren_map[old_p] = new_p
                    ren_paths.update((old_p, new_p))
                non_del.update(p for p in (old_p, new_p) if p)
            i += 2
        else:
            if i < len(toks) and (path := toks[i].lstrip("/")):
                (deleted if st == "D" and old_mode in _REGULAR_GIT_MODES else non_del).add(path)
            i += 1
    return frozenset(deleted), ren_map, frozenset(ren_paths), frozenset(non_del)


def _scan_sparse_skip_paths(code_root: Path) -> tuple[frozenset[str], bool]:
    try:
        proc = run_git(code_root, ["ls-files", "-v", "-z"], GitRunnerOptions(timeout=20))
    except (OSError, subprocess.SubprocessError):
        return _EMPTY_FS, True
    if proc.returncode != 0:
        return _EMPTY_FS, True
    skipped = {
        e[2:].lstrip("/")
        for e in proc.stdout.split("\0")
        if len(e) >= 3 and e[0] in ("S", "s") and e[1] == " " and e[2:].strip()
    }
    return frozenset(skipped), False


def _is_sparse_skipped(path: str, sparse_skip_paths: frozenset[str]) -> bool:
    return bool(path and sparse_skip_paths) and (
        path in sparse_skip_paths
        or any(
            path.startswith(f"{prefix.rstrip('/')}/")
            for prefix in sparse_skip_paths
            if prefix.strip("/")
        )
    )


def _scan_git_diff_tree(
    code_root: Path, base_ref: str
) -> tuple[frozenset[str], dict[str, str], frozenset[str], frozenset[str], bool]:
    try:
        with observed_code_tree(code_root) as obs:
            if obs is None:
                return _EMPTY_FS, {}, _EMPTY_FS, _EMPTY_FS, True
            args = [
                "diff-tree",
                "-r",
                "--find-renames",
                "--find-copies",
                "--raw",
                "-z",
                base_ref,
                obs.tree_id,
            ]
            proc = run_git(
                code_root, args, GitRunnerOptions(timeout=20, object_inputs=obs.object_directory)
            )
    except (WorktreeCaptureError, OSError, subprocess.SubprocessError):
        return _EMPTY_FS, {}, _EMPTY_FS, _EMPTY_FS, True
    if proc.returncode != 0:
        return _EMPTY_FS, {}, _EMPTY_FS, _EMPTY_FS, True
    return (*_parse_diff_tree_entries(proc.stdout), False)


def scan_code_deletion_evidence(
    code_root: Path,
    base_ref: str,
    file_diffs: Mapping[str, str],
    bundle: Mapping[str, Any] | None = None,
) -> CodeDeletionEvidence:
    """Collect single-pass Git diff-tree, sparse skip-worktree, and Stage 0 diff evidence."""
    gm = _d.as_map((bundle or {}).get("gitMeta"))
    eff_base = base_ref.strip() or _d.sval(gm, "baseTree") or _d.sval(gm, "baseCommit")
    diff_forbid = frozenset(
        p.lstrip("/") for p, t in file_diffs.items() if p and _diff_forbids_deletion(t)
    )
    if not (code_root / ".git").exists():
        return CodeDeletionEvidence(
            False, False, False, _EMPTY_FS, {}, _EMPTY_FS, _EMPTY_FS, _EMPTY_FS, diff_forbid
        )
    sparse, sparse_err = _scan_sparse_skip_paths(code_root)
    if not eff_base:
        return CodeDeletionEvidence(
            True, False, sparse_err, _EMPTY_FS, {}, _EMPTY_FS, _EMPTY_FS, sparse, diff_forbid
        )
    g_del, g_rmap, g_rpaths, g_nondel, diff_err = _scan_git_diff_tree(code_root, eff_base)
    return CodeDeletionEvidence(
        True,
        True,
        sparse_err or diff_err,
        g_del,
        g_rmap,
        g_rpaths,
        g_nondel,
        sparse,
        diff_forbid,
    )


def _positive_deletion_verified(doc_path: str, ev: CodeDeletionEvidence) -> bool:
    return (
        ev.git_diff_checked
        and not ev.git_unreadable
        and doc_path not in ev.diff_forbid_paths
        and not _is_sparse_skipped(doc_path, ev.sparse_skip_paths)
        and doc_path in ev.git_deleted_paths
        and doc_path not in ev.git_renamed_paths
        and doc_path not in ev.git_non_deleted_paths
    )


def classify_dependent_document(
    doc_path: str,
    code_root: Path,
    evidence: CodeDeletionEvidence,
    *,
    recorded_doc: str = "",
    hints: tuple[bool, bool] = (False, False),
) -> tuple[DocumentState, str]:
    """Classify one dependent's document fail-closed using Git diff evidence + confined ``lstat``."""
    edited_hint, _deleted_hint = hints
    target = doc_path.lstrip("/")
    recorded = recorded_doc.lstrip("/") or target
    if not target:
        return DocumentState.UNKNOWN, target
    renamed_dest = evidence.git_renamed_map.get(recorded) or evidence.git_renamed_map.get(target)
    if renamed_dest or (recorded != target) or target in evidence.git_renamed_paths:
        eff_doc = renamed_dest or target
        ok = (
            not evidence.git_unreadable
            and not _is_sparse_skipped(eff_doc, evidence.sparse_skip_paths)
            and inspect_confined_lstat(code_root, eff_doc) is PathLstatState.REGULAR_FILE
        )
        return (DocumentState.RENAMED if ok else DocumentState.UNKNOWN), eff_doc
    sparse_hit = _is_sparse_skipped(target, evidence.sparse_skip_paths) or _is_sparse_skipped(
        recorded, evidence.sparse_skip_paths
    )
    lstat_state = inspect_confined_lstat(code_root, target)
    if sparse_hit or lstat_state in (
        PathLstatState.NON_REGULAR,
        PathLstatState.UNCONFINED_OR_ERROR,
    ):
        return DocumentState.UNKNOWN, target
    if lstat_state is PathLstatState.ABSENT:
        state = (
            DocumentState.DELETED
            if _positive_deletion_verified(target, evidence)
            else DocumentState.UNKNOWN
        )
        return state, target
    if evidence.git_unreadable:
        return DocumentState.UNKNOWN, target
    return (DocumentState.EDITED if edited_hint else DocumentState.LIVE), target


def _merge_dependent_facts(existing: _d.Row, incoming: Mapping[str, Any]) -> _d.Row:
    merged = {**existing, **dict(incoming)}
    ex_doc, ex_rec = _d.sval(existing, "document"), _d.sval(existing, "recordedDocument")
    if ex_doc and ex_rec and ex_doc != ex_rec:
        merged["document"], merged["recordedDocument"] = ex_doc, ex_rec
    if existing.get("documentDeleted") is True or incoming.get("documentDeleted") is True:
        merged["documentDeleted"] = True
    if existing.get("inChangedDocument") is True or incoming.get("inChangedDocument") is True:
        merged["inChangedDocument"] = True
    return merged


def _hydrate_stored_dependent_facts(
    facts: _d.Row, stored: Mapping[str, Any] | None, evidence: CodeDeletionEvidence
) -> _d.Row:
    if not stored:
        return facts
    out = dict(facts)
    dids = [_d.sval(d, "id") for d in _d.as_maps(stored.get("deferrals")) if _d.sval(d, "id")]
    if dids:
        out["deferred"] = True
        out["deferralIds"] = list(dict.fromkeys([*(out.get("deferralIds") or ()), *dids]))
    cur_doc = _d.sval(stored, "document").lstrip("/")
    fact_doc = _d.sval(out, "document").lstrip("/")
    fact_rec = _d.sval(out, "recordedDocument").lstrip("/") or fact_doc
    if (
        cur_doc
        and cur_doc not in (fact_doc, fact_rec)
        and evidence.git_renamed_map.get(cur_doc) != fact_doc
    ):
        out["document"], out["recordedDocument"] = cur_doc, cur_doc
        out.pop("documentDeleted", None)
    return out


def _scan_deleted_candidate_dependents(
    ws: DependentWorkspaceInputs, evidence: CodeDeletionEvidence, by_id: dict[str, _d.Row]
) -> None:
    dep_dir = ws.memory_root / "knowledge" / "dependents"
    if not dep_dir.is_dir():
        return
    for path in sorted(dep_dir.glob("DPD-*.json")):
        doc = _d.read_json_dict(path)
        did, doc_p = _d.sval(doc, "id"), _d.sval(doc, "document")
        if not did or not doc_p or did in by_id:
            continue
        state, eff = classify_dependent_document(
            doc_p, ws.code_root, evidence, recorded_doc=doc_p, hints=(False, True)
        )
        if state is not DocumentState.DELETED:
            continue
        dids = [_d.sval(d, "id") for d in _d.as_maps(doc.get("deferrals")) if _d.sval(d, "id")]
        by_id[did] = {
            "document": eff,
            "recordedDocument": doc_p,
            "revision": doc.get("revision"),
            "deferred": bool(dids),
            "deferralIds": dids,
            "documentDeleted": True,
            "inChangedDocument": True,
        }


def _build_dependent_work_item(
    did: str,
    facts: _d.Row,
    ws: DependentWorkspaceInputs,
    evidence: CodeDeletionEvidence,
    load_stands_on: Callable[[Path, str], list[_d.Row]],
) -> _d.Row:
    stored = _d.load_stored_record(ws.memory_root, did)
    eff_facts = _hydrate_stored_dependent_facts(facts, stored, evidence)
    doc_p = _d.sval(eff_facts, "document")
    rec_p = _d.sval(eff_facts, "recordedDocument") or doc_p
    del_hint = eff_facts.get("documentDeleted") is True
    ed_hint = not del_hint and (
        bool(eff_facts.get("inChangedDocument") or eff_facts.get("inChangedDocumentWorklist"))
        or doc_p in ws.changed_files
        or (bool(rec_p) and rec_p != doc_p)
    )
    doc_state, eff_doc = classify_dependent_document(
        doc_p, ws.code_root, evidence, recorded_doc=rec_p, hints=(ed_hint, del_hint)
    )
    b_dids = [str(z) for z in (eff_facts.get("blockingDeferralIds") or ()) if str(z).strip()]
    dids = list(
        dict.fromkeys(
            [*(str(z) for z in (eff_facts.get("deferralIds") or ()) if str(z).strip()), *b_dids]
        )
    )
    has_blocking = bool(b_dids or eff_facts.get("hasBlockingDeferral"))
    return {
        "id": did,
        "document": eff_doc,
        "document_state": doc_state.value,
        "document_deleted": doc_state is DocumentState.DELETED,
        "document_edited": doc_state in (DocumentState.EDITED, DocumentState.RENAMED),
        "deferred": bool(eff_facts.get("deferred") or dids),
        "stale": _d.sval(eff_facts, "stalenessState") == "stale",
        "deferral_ids": dids,
        "blocking_deferral_ids": b_dids,
        "has_blocking_deferral": has_blocking,
        "facts": eff_facts,
        "existing_stands_on": load_stands_on(ws.memory_root, did),
        "unresolvable_links": list(eff_facts.get("unresolvableLinks") or ()),
    }


def collect_dependent_candidates(
    ws: DependentWorkspaceInputs,
    wl: Sequence[_d.Row],
    load_stands_on: Callable[[Path, str], list[_d.Row]],
) -> list[_d.Row]:
    """Collect and classify Stage 2B dependents, including deleted docs and blocking deferrals."""
    by_id: dict[str, _d.Row] = {}
    for w in wl:
        if (
            w.get("kind") == "changed_document"
            and not w.get("satisfiedBy")
            and (d := _d.sval(w, "subject"))
        ):
            by_id[d] = {**dict(_d.as_map(w.get("facts"))), "inChangedDocument": True}
    obs = _d.as_map((ws.bundle or {}).get("obligations"))
    for x in _d.as_maps(obs.get("touchedStaleDependents")):
        if d := _d.sval(x, "recordId") or _d.sval(x, "id") or _d.sval(x, "dependentId"):
            by_id[d] = _merge_dependent_facts(by_id.get(d, {}), x)
    merge_obligation_deferrals(obs, by_id)
    evidence = scan_code_deletion_evidence(ws.code_root, ws.base_commit, ws.file_diffs, ws.bundle)
    _scan_deleted_candidate_dependents(ws, evidence, by_id)
    mem_present = (ws.memory_root / "knowledge").is_dir() or (ws.memory_root / ".git").exists()
    items = [
        _build_dependent_work_item(did, f, ws, evidence, load_stands_on) for did, f in by_id.items()
    ]
    return [
        it
        for it in items
        if not (
            it.get("document_deleted") is True
            and mem_present
            and _d.load_stored_record(ws.memory_root, _d.sval(it, "id")) is None
        )
    ]


def verify_dependent_removal_authority(
    item: Mapping[str, Any], ws: DependentWorkspaceInputs
) -> bool:
    """Re-verify deletion + candidate stored-record document binding before emitting removal."""
    did = _d.sval(item, "id")
    if not did.startswith("DPD-") or item_document_state(item) is not DocumentState.DELETED:
        return False
    mem_present = (ws.memory_root / "knowledge").is_dir() or (ws.memory_root / ".git").exists()
    stored = _d.load_stored_record(ws.memory_root, did)
    if mem_present and stored is None:
        return False
    item_doc = _d.sval(item, "document").lstrip("/")
    if stored is not None:
        cur_doc = _d.sval(stored, "document").lstrip("/")
        if not cur_doc or (item_doc and cur_doc != item_doc):
            return False
        doc_p, rec_p = cur_doc, cur_doc
    else:
        doc_p = item_doc
        rec_p = _d.sval(_d.as_map(item.get("facts")), "recordedDocument").lstrip("/") or doc_p
    ev = scan_code_deletion_evidence(ws.code_root, ws.base_commit, ws.file_diffs, ws.bundle)
    state, _ = classify_dependent_document(
        doc_p, ws.code_root, ev, recorded_doc=rec_p, hints=(False, True)
    )
    return state is DocumentState.DELETED


def _resolve_memory_base_ref(ws: DependentWorkspaceInputs) -> str:
    gm = _d.as_map((ws.bundle or {}).get("gitMeta"))
    if ref := _d.sval(gm, "memoryBaseTree") or _d.sval(gm, "memoryBaseCommit"):
        return ref
    contract = ws.contract
    if contract is None and ws.contract_path is not None and ws.contract_path.is_file():
        try:
            contract = load_contract(ws.contract_path)
        except (AgentsRememberError, OSError, ValueError):
            contract = None
    if contract is not None:
        try:
            return recorded_memory_base(contract)
        except (AgentsRememberError, OSError, subprocess.SubprocessError, ValueError):
            if contract.memory_base_commit:
                return contract.memory_base_commit
    return "HEAD"


def _base_dependent_documents(ws: DependentWorkspaceInputs) -> tuple[dict[str, str], bool]:
    if not (ws.memory_root / ".git").exists():
        return {}, False
    ref = _resolve_memory_base_ref(ws)
    try:
        proc = run_git(
            ws.memory_root,
            ["ls-tree", "-r", "-z", "--name-only", ref, "--", "knowledge/dependents"],
            GitRunnerOptions(timeout=20),
        )
    except (OSError, subprocess.SubprocessError):
        return {}, True
    if proc.returncode != 0:
        return {}, True
    docs: dict[str, str] = {}
    for rel in proc.stdout.split("\0"):
        if not rel.endswith(".json"):
            continue
        try:
            show = run_git(ws.memory_root, ["show", f"{ref}:{rel}"], GitRunnerOptions(timeout=20))
        except (OSError, subprocess.SubprocessError):
            return {}, True
        if show.returncode != 0:
            return {}, True
        try:
            parsed = json.loads(show.stdout)
        except ValueError:
            continue
        if (
            isinstance(parsed, Mapping)
            and (did := _d.sval(parsed, "id"))
            and (dp := _d.sval(parsed, "document"))
        ):
            docs[did] = dp
    return docs, False


def _collect_disk_dependent_docs(memory_root: Path) -> tuple[dict[str, tuple[str, str]], set[str]]:
    doc_by_id: dict[str, tuple[str, str]] = {}
    disk_ids: set[str] = set()
    dep_dir = memory_root / "knowledge" / "dependents"
    if not dep_dir.is_dir():
        return doc_by_id, disk_ids
    for p in sorted(dep_dir.glob("DPD-*.json")):
        doc = _d.read_json_dict(p)
        did = _d.sval(doc, "id") or p.stem.split("_", 1)[0]
        if did.startswith("DPD-"):
            disk_ids.add(did)
            if dp := _d.sval(doc, "document"):
                doc_by_id[did] = (dp, dp)
    return doc_by_id, disk_ids


def authorized_deleted_dependent_ids(ws: DependentWorkspaceInputs) -> frozenset[str]:
    """Return exact ``DPD-*`` IDs authorized for removal/retirement in Stage 3 repair paths."""
    ev = scan_code_deletion_evidence(ws.code_root, ws.base_commit, ws.file_diffs, ws.bundle)
    if ev.git_unreadable:
        return _EMPTY_FS
    doc_by_id, disk_ids = _collect_disk_dependent_docs(ws.memory_root)
    base_docs, base_err = _base_dependent_documents(ws)
    if base_err:
        return _EMPTY_FS
    for did, dp in base_docs.items():
        if did not in disk_ids:
            doc_by_id.setdefault(did, (dp, dp))
    for w in _d.as_maps(_d.as_map((ws.bundle or {}).get("obligations")).get("worklistItems")):
        if w.get("kind") == "changed_document" and (did := _d.sval(w, "subject")):
            f = _d.as_map(w.get("facts"))
            if did not in disk_ids and (dp := _d.sval(f, "document")):
                doc_by_id.setdefault(did, (dp, _d.sval(f, "recordedDocument") or dp))
    return frozenset(
        did
        for did, (dp, rec_p) in doc_by_id.items()
        if classify_dependent_document(
            dp, ws.code_root, ev, recorded_doc=rec_p, hints=(False, True)
        )[0]
        is DocumentState.DELETED
    )


def _ctx_contract(ctx: Any) -> WorktreeContract | None:
    bridge = getattr(ctx, "bridge", None)
    if bridge is None or not hasattr(bridge, "contract"):
        return None
    try:
        contract = bridge.contract
    except (AgentsRememberError, OSError, ValueError, RuntimeError, AttributeError):
        return None
    return contract if isinstance(contract, WorktreeContract) else None


def stage3_dep_removal_bounds(ctx: Any) -> DependentRemovalBounds:
    """Compute authorized and already-removed deleted ``DPD-*`` IDs for Stage 3 repair."""
    bundle = ctx.stage1.post_stage1_bundle or ctx.stage0.bundle
    ws = DependentWorkspaceInputs(
        ctx.cfg.code_root,
        ctx.cfg.memory_root,
        ctx.stage0.base_commit,
        ctx.stage0.file_diffs,
        bundle,
        contract=_ctx_contract(ctx),
        contract_path=getattr(ctx.cfg, "contract_path", None),
    )
    auth = authorized_deleted_dependent_ids(ws)
    mem_present = (ctx.cfg.memory_root / "knowledge").is_dir() or (
        ctx.cfg.memory_root / ".git"
    ).exists()
    rem = (
        frozenset(d for d in auth if _d.load_stored_record(ctx.cfg.memory_root, d) is None)
        if mem_present
        else _EMPTY_FS
    )
    return DependentRemovalBounds(authorized=auth, already_removed=rem)


def guard_outgoing_draft_dependent_removals(ctx: Any, draft: _d.HandoffDraft) -> None:
    """Abort fail-closed before dry-run/commit if outgoing draft holds unauthorized DPD ops."""
    if not draft_touches_dependent_or_remove(draft):
        return
    bounds = stage3_dep_removal_bounds(ctx)
    if errs := validate_outgoing_draft_dependent_removals(draft, bounds):
        _cfg.abort(
            _cfg.StopReason.GATE_FAILED,
            f"stage3_dep_guard: outgoing draft violates dependent removal bounds: {'; '.join(errs)}",
        )
