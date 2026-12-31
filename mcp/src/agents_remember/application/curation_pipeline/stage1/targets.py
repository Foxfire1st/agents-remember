"""Stage 1 target classification, symlink-safe lstat checks, short-circuit, and allowed_actions."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from agents_remember.application.knowledge_worklist.unexplained import answering_trace_subjects
from agents_remember.application.worktree_code_state import (
    WorktreeCaptureError,
    observed_code_tree,
)
from agents_remember.kernel.git_command import GitRunnerOptions, run_git
from agents_remember.memory_quality.converted_cards import card_sidecar_path, is_overview
from agents_remember.models.curation_pipeline import records as _rec
from agents_remember.worktrees.modules import onboarding_trace as _ot

from .. import draft as _d
from . import renderer as _r

PathLstatState = _rec.PathLstatState
CardPresence = _rec.CardPresence
ScopeActionKind = _rec.ScopeActionKind
Stage1TargetObs = _rec.Stage1TargetObs
should_short_circuit_deleted_uncarded = _rec.should_short_circuit_deleted_uncarded
derive_allowed_actions = _rec.derive_allowed_actions

_ABSENT: Final = "absent"
_EMPTY_GIT_BLOB: Final = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
_EMPTY_SHA256: Final = "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
_RENAME_KEYS: Final = ("renamedTo", "renamedFrom", "previousPath", "oldPath", "newPath", "rename")


@dataclass(frozen=True, slots=True)
class DeletedUncardedTarget:
    card_rel: str
    subject: str
    representative: str
    bound_sources: tuple[str, ...]
    evidence_digest: str


@dataclass(frozen=True, slots=True)
class Stage1TargetRoots:
    code_root: Path
    memory_root: Path
    base_commit: str = ""


@dataclass(frozen=True, slots=True)
class Stage1TargetPlan:
    traces: dict[str, _d.Row] = field(default_factory=dict)
    refs: dict[str, _d.Row] = field(default_factory=dict)
    short_circuited: dict[str, DeletedUncardedTarget] = field(default_factory=dict)
    observations: dict[str, Stage1TargetObs] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _BundleScan:
    all_wl_traces: dict[str, _d.Row]
    full_traces: dict[str, _d.Row]
    uncovered_by_card: dict[str, list[_d.Row]]
    all_by_sidecar_cards: frozenset[str]
    refs: dict[str, _d.Row]
    renamed_sources: frozenset[str]
    non_deleted_paths: frozenset[str]
    rename_scan_unreadable: bool
    added_blobs: frozenset[str]
    added_sha256s: frozenset[str]
    base_memory_paths: frozenset[str] | None
    base_memory_unreadable: bool


def _confined_rel_parts(rel_path: str) -> tuple[str, ...] | None:
    if not rel_path or "\0" in rel_path or "\\" in rel_path or rel_path.startswith("/"):
        return None
    parts = tuple(rel_path.split("/"))
    return None if any(p in ("", ".", "..") for p in parts) else parts


def _lstat_mode(path: Path) -> tuple[int | None, PathLstatState | None]:
    try:
        return os.lstat(path).st_mode, None
    except FileNotFoundError:
        return None, PathLstatState.ABSENT
    except OSError:
        return None, PathLstatState.UNCONFINED_OR_ERROR


def _walk_confined_parents(
    root: Path, parents: tuple[str, ...]
) -> tuple[Path, PathLstatState | None]:
    cur = root
    for part in parents:
        cur = cur / part
        mode, early = _lstat_mode(cur)
        if early is not None or mode is None:
            return cur, early or PathLstatState.UNCONFINED_OR_ERROR
        if stat.S_ISLNK(mode):
            return cur, PathLstatState.UNCONFINED_OR_ERROR
        if not stat.S_ISDIR(mode):
            return cur, PathLstatState.NON_REGULAR
    return cur, None


def inspect_confined_lstat(root: Path, rel_path: str) -> PathLstatState:
    """Walk every path component under ``root`` with ``os.lstat`` without following symlinks."""
    parts = _confined_rel_parts(rel_path)
    try:
        root_ok = parts is not None and stat.S_ISDIR(os.stat(root).st_mode)
    except OSError:
        root_ok = False
    if not root_ok or parts is None:
        return PathLstatState.UNCONFINED_OR_ERROR
    cur, early = _walk_confined_parents(root, parts[:-1])
    if early is not None:
        return early
    mode, leaf_early = _lstat_mode(cur / parts[-1])
    if leaf_early is not None or mode is None:
        return leaf_early or PathLstatState.UNCONFINED_OR_ERROR
    if not stat.S_ISLNK(mode) and stat.S_ISREG(mode):
        return PathLstatState.REGULAR_FILE
    return PathLstatState.NON_REGULAR


def _card_presence(root: Path, crel: str) -> CardPresence:
    st = inspect_confined_lstat(root, crel)
    if st is PathLstatState.ABSENT:
        return CardPresence.ABSENT
    if st is PathLstatState.REGULAR_FILE:
        return CardPresence.REGULAR_FILE
    return CardPresence.NON_REGULAR_OR_ERROR


def _trace_card_rel(item: Mapping[str, Any]) -> str:
    facts = _d.as_map(item.get("facts"))
    if raw := _d.sval(facts, "markdown") or _d.sval(facts, "cardPath"):
        return _r.as_onboarding_rel(raw)
    return _r.trace_subject_to_card_rel(_d.sval(item, "subject"))


def _is_uncovered_trace_record(rec: Mapping[str, Any]) -> bool:
    return (
        rec.get("coverageState") == "uncovered"
        and not rec.get("satisfiedBy")
        and "onboarding_trace" in (rec.get("admits") or ())
    )


def _uncovered_trace_sources(wl: Sequence[_d.Row], unexp: Sequence[_d.Row]) -> list[str]:
    out = {
        s.removeprefix(_ot.SUBJECT_PREFIX).lstrip("/")
        for s in answering_trace_subjects(it for it in wl if not it.get("satisfiedBy"))
        if s.startswith(_ot.SUBJECT_PREFIX)
    }
    out.update(_d.sval(h, "path").lstrip("/") for h in unexp if _is_uncovered_trace_record(h))
    return sorted(s for s in out if s)


def _collect_traces_and_refs(
    wl: Sequence[_d.Row], unexp: Sequence[_d.Row], by_sc: Sequence[_d.Row]
) -> tuple[dict[str, _d.Row], dict[str, _d.Row], dict[str, _d.Row]]:
    all_wl_traces = {
        crel: it
        for it in wl
        if it.get("kind") == "onboarding_trace" and (crel := _trace_card_rel(it))
    }
    traces = {
        crel: it
        for crel, it in all_wl_traces.items()
        if not (it.get("satisfiedBy") and not _d.as_map(it.get("facts")).get("sidecarUnreadable"))
    }
    for src in _uncovered_trace_sources(wl, unexp):
        crel, _ = _r.source_to_card_paths(src)
        facts = {"markdown": crel, "cardPath": crel, "sources": [src], "sourcePath": src}
        traces.setdefault(
            crel, {"kind": "onboarding_trace", "subject": _ot.card_subject(src), "facts": facts}
        )
    refs = {
        c: e
        for e in by_sc
        if (int(e.get("judgmentCount") or 0) > 0 or bool(e.get("judgmentAnchors")))
        and (c := _r.as_onboarding_rel(_d.sval(e, "document")))
    }
    return all_wl_traces, traces, refs


def collect_stage1_targets(
    bundle: Mapping[str, Any],
) -> tuple[dict[str, _d.Row], dict[str, _d.Row]]:
    """Collect Stage 1 onboarding trace targets and judgment reference-anchor targets."""
    obs = _d.as_map(bundle.get("obligations"))
    wl = _d.as_maps(obs.get("worklistItems"))
    unexp = _d.as_maps(bundle.get("unexplainedHunks") or obs.get("unexplainedHunks"))
    by_sc = _d.as_maps(_d.as_map(obs.get("referenceAnchors")).get("bySidecar"))
    return _collect_traces_and_refs(wl, unexp, by_sc)[1:]


def _base_memory_paths(
    memory_root: Path, bundle: Mapping[str, Any]
) -> tuple[frozenset[str] | None, bool]:
    if not (memory_root / ".git").exists():
        return None, False
    gm = _d.as_map(bundle.get("gitMeta"))
    ref = _d.sval(gm, "memoryBaseTree") or _d.sval(gm, "memoryBaseCommit") or "HEAD"
    proc = _d.git_run(
        memory_root, "ls-tree", "-r", "-z", "--name-only", ref, "--", "onboarding", timeout=20
    )
    if proc.returncode != 0:
        return None, True
    raw = proc.stdout.decode("utf-8", "surrogateescape").split("\0")
    return frozenset(p for p in raw if p), False


def _parse_diff_tree_status(stdout: str) -> tuple[set[str], set[str]]:
    toks, renamed, non_deleted, i = stdout.split("\0"), set[str](), set[str](), 0
    while i < len(toks):
        st, i = toks[i], i + 1
        if not st:
            continue
        if st.startswith(("R", "C")):
            if i + 1 < len(toks):
                old_p, new_p = toks[i].lstrip("/"), toks[i + 1].lstrip("/")
                renamed.update((old_p, new_p))
                non_deleted.update((old_p, new_p))
            i += 2
        else:
            if i < len(toks) and st != "D":
                non_deleted.add(toks[i].lstrip("/"))
            i += 1
    return {p for p in renamed if p}, {p for p in non_deleted if p}


def _git_tree_renames_and_non_deletions(
    code_root: Path, base_ref: str
) -> tuple[frozenset[str], frozenset[str], bool]:
    """Diff ``base_ref`` against the captured candidate tree (including untracked files)."""
    if not base_ref or not (code_root / ".git").exists():
        return frozenset(), frozenset(), False
    try:
        with observed_code_tree(code_root) as obs:
            if obs is None:
                return frozenset(), frozenset(), True
            proc = run_git(
                code_root,
                [
                    "diff-tree",
                    "-r",
                    "--find-renames",
                    "--find-copies",
                    "--name-status",
                    "-z",
                    base_ref,
                    obs.tree_id,
                ],
                GitRunnerOptions(timeout=20, object_inputs=obs.object_directory),
            )
    except (WorktreeCaptureError, OSError):
        return frozenset(), frozenset(), True
    if proc.returncode != 0:
        return frozenset(), frozenset(), True
    renamed, non_deleted = _parse_diff_tree_status(proc.stdout)
    return frozenset(renamed), frozenset(non_deleted), False


def _has_rename_marker(m: Mapping[str, Any]) -> bool:
    return any(bool(m.get(k)) for k in _RENAME_KEYS)


def _safe_card_rel(raw_path: str) -> str:
    try:
        return _r.source_to_card_paths(raw_path)[0] if raw_path else ""
    except ValueError:
        return ""


def _collect_added_digests(unexp: Sequence[_d.Row]) -> tuple[frozenset[str], frozenset[str]]:
    blobs, shas = set[str](), set[str]()
    for rec in unexp:
        if _d.sval(rec, "status") != "added":
            continue
        if (cb := _d.sval(rec, "candidateBlob")) and cb not in (_ABSENT, _EMPTY_GIT_BLOB):
            blobs.add(cb)
        if (cs := _d.sval(rec, "candidateSha256")) and cs not in (_ABSENT, _EMPTY_SHA256):
            shas.add(cs)
    return frozenset(blobs), frozenset(shas)


def _scan_unexp_records(
    unexp: Sequence[_d.Row], renamed: set[str], non_deleted: set[str]
) -> tuple[dict[str, list[_d.Row]], frozenset[str], frozenset[str]]:
    uncovered: dict[str, list[_d.Row]] = {}
    for rec in unexp:
        rp = _d.sval(rec, "path").lstrip("/")
        if rp and _d.sval(rec, "status") != "deleted":
            non_deleted.add(rp)
        if rp and _has_rename_marker(rec):
            renamed.add(rp)
        if _is_uncovered_trace_record(rec) and (crel := _safe_card_rel(rp)):
            uncovered.setdefault(crel, []).append(rec)
    return uncovered, *_collect_added_digests(unexp)


def _scan_bundle(bundle: Mapping[str, Any], roots: Stage1TargetRoots) -> _BundleScan:
    obs = _d.as_map(bundle.get("obligations"))
    wl = _d.as_maps(obs.get("worklistItems"))
    unexp = _d.as_maps(bundle.get("unexplainedHunks") or obs.get("unexplainedHunks"))
    by_sc = _d.as_maps(_d.as_map(obs.get("referenceAnchors")).get("bySidecar"))
    all_wl_traces, full_traces, refs = _collect_traces_and_refs(wl, unexp, by_sc)
    all_by_sc = frozenset(c for e in by_sc if (c := _r.as_onboarding_rel(_d.sval(e, "document"))))
    git_ren, git_non_del, ren_unreadable = _git_tree_renames_and_non_deletions(
        roots.code_root, roots.base_commit
    )
    renamed, non_deleted = set(git_ren), set(git_non_del)
    uncovered, added_b, added_s = _scan_unexp_records(unexp, renamed, non_deleted)
    base_paths, base_unreadable = _base_memory_paths(roots.memory_root, bundle)
    return _BundleScan(
        all_wl_traces,
        full_traces,
        uncovered,
        all_by_sc,
        refs,
        frozenset(renamed),
        frozenset(non_deleted),
        ren_unreadable,
        added_b,
        added_s,
        base_paths,
        base_unreadable,
    )


def _extract_record_sources(rec: Mapping[str, Any], rep: str) -> tuple[tuple[str, ...], bool]:
    raw_seq = rec.get("identicalGroupMembers")
    if isinstance(raw_seq, Sequence) and not isinstance(raw_seq, (str, bytes)) and raw_seq:
        raw_list = [str(x).strip() for x in raw_seq]
    else:
        rp = _d.sval(rec, "path").lstrip("/")
        raw_list = [rp] if rp else []
    if not raw_list or any(_confined_rel_parts(p) is None for p in raw_list):
        return (), False
    bound, rp = tuple(sorted(set(raw_list))), _d.sval(rec, "path").lstrip("/")
    return (bound, True) if (rep in bound and (not rp or rp == rep)) else ((), False)


def _record_has_rename_signal(
    rec: Mapping[str, Any], bound_sources: tuple[str, ...], scan: _BundleScan
) -> bool:
    status = _d.sval(rec, "status")
    base_blob = _d.sval(rec, "baseBlob")
    base_sha = _d.sval(rec, "baseSha256")
    return (
        scan.rename_scan_unreadable
        or status in ("renamed", "copied")
        or _has_rename_marker(rec)
        or any(s in scan.renamed_sources or s in scan.non_deleted_paths for s in bound_sources)
        or (bool(base_blob) and base_blob in scan.added_blobs)
        or (bool(base_sha) and base_sha in scan.added_sha256s)
    )


def _record_has_positive_deletion(
    rec: Mapping[str, Any], bound_sources: tuple[str, ...], scan: _BundleScan
) -> tuple[bool, bool]:
    rename_hit = _record_has_rename_signal(rec, bound_sources, scan)
    if _d.sval(rec, "status") != "deleted":
        return False, rename_hit
    cand_sha, cand_blob = _d.sval(rec, "candidateSha256"), _d.sval(rec, "candidateBlob")
    return (_ABSENT in (cand_sha, cand_blob)), rename_hit


def _evaluate_sources(
    crel: str, recs: Sequence[_d.Row], code_root: Path, scan: _BundleScan
) -> tuple[tuple[str, ...], bool, bool, bool, bool]:
    rep = _r.card_to_source_path(crel)
    live_regular = inspect_confined_lstat(code_root, rep) is PathLstatState.REGULAR_FILE
    if not recs:
        return (), False, False, live_regular, scan.rename_scan_unreadable
    agreed: tuple[str, ...] | None = None
    all_deleted, rename_or_mixed = True, False
    for rec in recs:
        bound, valid = _extract_record_sources(rec, rep)
        if not valid or (agreed is not None and agreed != bound):
            return (), False, False, live_regular, True
        agreed = bound
        pos_del, r_hit = _record_has_positive_deletion(rec, bound, scan)
        rename_or_mixed, all_deleted = rename_or_mixed or r_hit, all_deleted and pos_del
    assert agreed is not None
    states = [inspect_confined_lstat(code_root, s) for s in agreed]
    all_absent = all(st is PathLstatState.ABSENT for st in states)
    if len(agreed) > 1 and any(st is PathLstatState.REGULAR_FILE for st in states):
        rename_or_mixed = True
    return agreed, all_deleted, all_absent, live_regular, rename_or_mixed


def _evidence_digest(card_rel: str, subject: str, bound_sources: Sequence[str]) -> str:
    doc = {
        "card": card_rel,
        "rule": _d.STAGE1_DELETED_UNCARDED_RULE,
        "sources": sorted(bound_sources),
        "subject": subject,
    }
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _wl_trace_flags(wl_trace: Mapping[str, Any] | None) -> tuple[bool, bool]:
    if wl_trace is None:
        return False, False
    facts = _d.as_map(wl_trace.get("facts"))
    return bool(facts.get("sidecarUnreadable")), bool(facts.get("countedChange"))


def _member_has_card_artifact(
    crel: str, bound: Sequence[str], mem: Path, scan: _BundleScan
) -> bool:
    for src in bound:
        mcrel = _safe_card_rel(src)
        if not mcrel or mcrel == crel:
            continue
        msc = card_sidecar_path(mcrel)
        if (
            inspect_confined_lstat(mem, mcrel) is not PathLstatState.ABSENT
            or inspect_confined_lstat(mem, msc) is not PathLstatState.ABSENT
            or mcrel in scan.all_wl_traces
            or mcrel in scan.all_by_sidecar_cards
            or (
                scan.base_memory_paths is not None
                and (mcrel in scan.base_memory_paths or msc in scan.base_memory_paths)
            )
        ):
            return True
    return False


def _observe_card(
    crel: str, roots: Stage1TargetRoots, scan: _BundleScan
) -> tuple[Stage1TargetObs, tuple[str, ...]]:
    is_ov, sc_rel = is_overview(crel), card_sidecar_path(crel)
    card_state = _card_presence(roots.memory_root, crel)
    sc_absent = inspect_confined_lstat(roots.memory_root, sc_rel) is PathLstatState.ABSENT
    recs = scan.uncovered_by_card.get(crel, ())
    wl_trace = scan.all_wl_traces.get(crel)
    unreadable, counted = _wl_trace_flags(wl_trace)
    in_base = scan.base_memory_unreadable or (
        scan.base_memory_paths is not None
        and (crel in scan.base_memory_paths or sc_rel in scan.base_memory_paths)
    )
    src_vals: tuple[tuple[str, ...], bool, bool, bool, bool] = (
        ((), False, False, False, False)
        if is_ov
        else _evaluate_sources(crel, recs, roots.code_root, scan)
    )
    bound, all_del, all_abs, live_reg, rmix = src_vals
    other_side = (
        (wl_trace is not None)
        or in_base
        or _member_has_card_artifact(crel, bound, roots.memory_root, scan)
    )
    obs = Stage1TargetObs(
        is_overview=is_ov,
        card_state=card_state,
        sidecar_absent=sc_absent,
        memory_pair_other_side=other_side,
        has_ref_anchor_entry=(crel in scan.all_by_sidecar_cards) or (crel in scan.refs),
        sidecar_unreadable=unreadable,
        counted_card_change=counted,
        has_required_stale_refs=crel in scan.refs,
        has_bound_sources=bool(bound),
        all_sources_bundle_deleted=all_del,
        all_sources_lstat_absent=all_abs,
        source_live_regular=live_reg,
        rename_or_mixed_group=rmix,
    )
    return obs, bound


def classify_stage1_targets(
    bundle: Mapping[str, Any], code_root: Path, memory_root: Path, *, base_commit: str = ""
) -> Stage1TargetPlan:
    """Classify Stage 1 targets before diff fitting, separating 0-LLM deleted-uncarded leaves."""
    gm = _d.as_map(bundle.get("gitMeta"))
    eff_base = base_commit or _d.sval(gm, "baseTree") or _d.sval(gm, "baseCommit")
    roots = Stage1TargetRoots(code_root, memory_root, eff_base)
    scan = _scan_bundle(bundle, roots)
    active_traces: dict[str, _d.Row] = {}
    short_circuited: dict[str, DeletedUncardedTarget] = {}
    observations: dict[str, Stage1TargetObs] = {}
    for crel in sorted(set(scan.full_traces) | set(scan.refs)):
        obs, bound = _observe_card(crel, roots, scan)
        if should_short_circuit_deleted_uncarded(obs):
            rep = _r.card_to_source_path(crel)
            subj = _ot.card_subject(rep)
            short_circuited[crel] = DeletedUncardedTarget(
                crel, subj, rep, bound, _evidence_digest(crel, subj, bound)
            )
        else:
            if crel in scan.full_traces:
                active_traces[crel] = scan.full_traces[crel]
            observations[crel] = obs
    return Stage1TargetPlan(active_traces, scan.refs, short_circuited, observations)


def observe_scoped_card_target(
    card_rel: str, code_root: Path, memory_root: Path, *, note_only: bool
) -> Stage1TargetObs:
    """Build a ``Stage1TargetObs`` for a scoped repair directive card target."""
    is_ov = is_overview(card_rel)
    sc_rel = card_sidecar_path(card_rel)
    sc_absent = inspect_confined_lstat(memory_root, sc_rel) is PathLstatState.ABSENT
    live_reg = (
        False
        if is_ov
        else inspect_confined_lstat(code_root, _r.card_to_source_path(card_rel))
        is PathLstatState.REGULAR_FILE
    )
    kind = ScopeActionKind.SCOPED_NOTE_ONLY if note_only else ScopeActionKind.SCOPED_EDIT
    return Stage1TargetObs(
        is_overview=is_ov,
        card_state=_card_presence(memory_root, card_rel),
        sidecar_absent=sc_absent,
        memory_pair_other_side=True,
        has_bound_sources=not is_ov,
        source_live_regular=live_reg,
        scope_kind=kind,
    )


def _deleted_trace_reason(target: DeletedUncardedTarget) -> str:
    n = len(target.bound_sources)
    if n == 1:
        return (
            f"Source file '{target.representative}' was deleted in the candidate "
            "and no onboarding card or sidecar exists."
        )
    return (
        f"All {n} identical deleted source files for '{target.representative}' were deleted "
        "in the candidate and no onboarding card or sidecar exists."
    )


def emit_deleted_uncarded_traces(
    draft: _d.HandoffDraft,
    provenance: _d.ProvenanceLedger,
    short_circuited: Mapping[str, DeletedUncardedTarget],
    post_stage1_bundle: Mapping[str, Any],
    roots: Stage1TargetRoots,
) -> list[str]:
    """Reconfirm short-circuited targets after bundle rebuild and emit deterministic rows."""
    if not short_circuited:
        return []
    reconfirmed = classify_stage1_targets(
        post_stage1_bundle, roots.code_root, roots.memory_root, base_commit=roots.base_commit
    ).short_circuited
    emitted: list[str] = []
    for crel in sorted(short_circuited):
        initial, confirmed = short_circuited[crel], reconfirmed.get(crel)
        if confirmed is None or confirmed.subject != initial.subject:
            al = {
                "kind": "stage1_deleted_uncarded_not_reconfirmed",
                "card": crel,
                "subject": initial.subject,
            }
            provenance.deterministic_alignments.append(al)
            continue
        row = {
            "subject": confirmed.subject,
            "disposition": "no_impact",
            "reason": _deleted_trace_reason(confirmed),
        }
        draft.upsert_history(row)
        origin = _d.DeterministicOrigin(
            _d.STAGE1_DELETED_UNCARDED_RULE,
            _d.STAGE1_DELETED_UNCARDED_PHASE,
            confirmed.subject,
            confirmed.evidence_digest,
        )
        item = _d.ProvenanceItem(
            "history",
            confirmed.subject,
            "",
            _d.STAGE1_DELETED_UNCARDED_PHASE,
            "",
            deterministic=origin,
        )
        provenance.record(item)
        provenance.deterministic_alignments.append(
            {
                "kind": "stage1_deleted_uncarded_short_circuit",
                "rule": _d.STAGE1_DELETED_UNCARDED_RULE,
                "card": crel,
                "subject": confirmed.subject,
                "sources": list(confirmed.bound_sources),
                "evidenceDigest": confirmed.evidence_digest,
            }
        )
        emitted.append(crel)
    return emitted
