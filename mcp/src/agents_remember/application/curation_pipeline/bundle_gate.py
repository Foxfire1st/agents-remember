"""Zero-regex curation bundle completeness gate, diff-truncation, and path confinement helpers."""

from __future__ import annotations

import difflib
import json
import os
import stat
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Any

from agents_remember.models.curation_pipeline import records as _rec
from agents_remember.models.knowledge_files.documents import ONBOARDING_ROOT

from . import config as _cfg
from . import draft as _d

__all__ = [
    "PathLstatState",
    "as_onboarding_rel",
    "compact_clamped_hunks",
    "confined_sidecar_under_root",
    "extract_hunk_block_from_diff",
    "inspect_confined_lstat",
    "is_diff_clamped",
    "knowledge_change_anchor_ids",
    "knowledge_change_anchor_paths",
    "load_confined_onboarding_sidecar_json",
    "onboarding_doc_to_card_rel",
    "pass2_bad_card_rel",
    "read_confined_recreated_diff",
    "read_confined_untracked_diff",
    "require_complete_bundle",
    "required_cover_ids_from_anchors",
    "resolve_confined_onboarding_sidecar",
    "resolve_invariant_hunk_diffs",
    "resolve_stage2_hunk_diff",
    "sidecar_entry_card_rel",
]

PathLstatState = _rec.PathLstatState

_CLAMPED_MARKER = "[diff clamped]"
_DEGRADED_STATES = frozenset({"degraded", "incomplete"})
_SHARED_DIFF_PLACEHOLDER = "(see LEAF SHARED CONTEXT)"
_FULL_DIFF_PLACEHOLDER = "(see full file diff in diffs)"
_KNOWLEDGE_CHANGE_KEYS = ("added", "retired", "reanchored")


def _format_incomplete_items(raw: Any) -> list[str]:
    if raw is None or raw in ([], ""):
        return []
    seq = raw if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) else (raw,)
    out: list[str] = []
    for item in seq:
        if isinstance(item, Mapping):
            inp = _d.sval(item, "input") or "<unknown>"
            det = _d.sval(item, "detail")
            out.append(f"{inp}: {det}" if det else inp)
        elif text := str(item).strip():
            out.append(text)
        else:
            out.append("<blank incomplete entry>")
    return out


def _obligations_degraded_reason(obs: Any) -> str | None:
    if not isinstance(obs, Mapping):
        return f"obligations missing or non-mapping (got {type(obs).__name__})"
    ob_state = _d.sval(obs, "state").lower()
    ob_inc = obs.get("incomplete") is True
    ob_reason = _d.sval(obs, "incompleteReason")
    if not (ob_state in _DEGRADED_STATES or ob_inc or ob_reason):
        return None
    parts: list[str] = []
    if ob_state in _DEGRADED_STATES:
        parts.append(f"state={ob_state!r}")
    if ob_inc:
        parts.append("incomplete=True")
    if ob_reason:
        parts.append(f"incompleteReason={ob_reason!r}")
    return f"obligations degraded ({', '.join(parts)})"


def require_complete_bundle(bundle: Any, *, stage: str = "") -> None:
    """Fail closed when a curation bundle is incomplete or carries degraded obligations."""
    prefix = f"{stage}: " if stage else ""
    if not isinstance(bundle, Mapping):
        _cfg.abort(
            _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"{prefix}curation bundle must be a mapping, got {type(bundle).__name__}",
        )
    reasons: list[str] = []
    state = _d.sval(bundle, "state")
    if state != "complete":
        reasons.append(f"state={state or '<missing>'!r} (expected 'complete')")
    if inc := _format_incomplete_items(bundle.get("incomplete")):
        reasons.append(f"incomplete=[{'; '.join(inc)}]")
    if deg := _obligations_degraded_reason(bundle.get("obligations")):
        reasons.append(deg)
    if reasons:
        _cfg.abort(
            _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"{prefix}refusing incomplete/degraded curation bundle: {'; '.join(reasons)}",
        )


def is_diff_clamped(entry: Mapping[str, Any], bundle: Mapping[str, Any] | None = None) -> bool:
    """Return True when a bundle hunk or unexplained record carries clamped ``diffText``."""
    if entry.get("diffTruncated") is True:
        return True
    raw_txt = entry.get("diffText")
    txt = raw_txt if isinstance(raw_txt, str) else ""
    norm = txt.replace("\r\n", "\n").rstrip("\n")
    if norm == _CLAMPED_MARKER or norm.endswith(f"\n{_CLAMPED_MARKER}"):
        return True
    return (
        entry.get("diffTruncated") is not False
        and isinstance(bundle, Mapping)
        and _d.sval(bundle, "truncationReason") == "diff_text_clamped"
        and "diffText" in entry
        and not txt.strip()
    )


def _non_blank_diff(file_diffs: Mapping[str, str], path: str) -> str:
    raw = file_diffs.get(path)
    return raw if isinstance(raw, str) and raw.strip() else ""


def _parse_range_token(tok: str, prefix: str) -> tuple[int, int] | None:
    if not tok.startswith(prefix):
        return None
    body = tok[1:]
    if "," in body:
        s, _, c = body.partition(",")
        return (
            (int(s), int(c))
            if s.isascii() and s.isdigit() and c.isascii() and c.isdigit()
            else None
        )
    return (int(body), 1) if body.isascii() and body.isdigit() else None


def _parse_unified_header(line: str) -> tuple[int, int, int, int, str] | None:
    if not line.startswith("@@ "):
        return None
    parts = line.split(" ", 4)
    if len(parts) < 4 or parts[3] != "@@":
        return None
    old_r = _parse_range_token(parts[1], "-")
    new_r = _parse_range_token(parts[2], "+")
    if old_r is None or new_r is None:
        return None
    canon = f"@@ -{old_r[0]},{old_r[1]} +{new_r[0]},{new_r[1]} @@"
    return old_r[0], old_r[1], new_r[0], new_r[1], canon


def _split_unified_blocks(diff_text: str) -> list[tuple[int, int, int, int, str, str]]:
    blocks: list[tuple[int, int, int, int, str, str]] = []
    cur_hdr: tuple[int, int, int, int, str] | None = None
    cur_lines: list[str] = []
    for line in diff_text.splitlines():
        if parsed := _parse_unified_header(line):
            if cur_hdr is not None:
                blocks.append((*cur_hdr, "\n".join(cur_lines)))
            cur_hdr, cur_lines = parsed, [line]
        elif cur_hdr is not None:
            cur_lines.append(line)
    if cur_hdr is not None:
        blocks.append((*cur_hdr, "\n".join(cur_lines)))
    return blocks


def _span_contains(start: int, count: int, inner_start: int, inner_count: int) -> bool:
    if inner_count == 0:
        return start - 1 <= inner_start <= start + count
    return start <= inner_start and inner_start + inner_count - 1 <= start + count - 1


def _pair_ints(raw: Any) -> tuple[int, int] | None:
    if (
        isinstance(raw, Sequence)
        and not isinstance(raw, (str, bytes))
        and len(raw) == 2
        and type(raw[0]) is int
        and type(raw[1]) is int
    ):
        return raw[0], raw[1]
    return None


def extract_hunk_block_from_diff(full_diff: str, entry: Mapping[str, Any]) -> str | None:
    """Extract the matching unified ``@@`` hunk block for ``entry`` (zero regexes)."""
    src = (
        entry
        if any(k in entry for k in ("diffBlockHeader", "baseSpan", "candidateSpan"))
        else _d.as_map(entry.get("facts"))
    )
    raw_hdr = _d.sval(src, "diffBlockHeader")
    parsed_hdr = _parse_unified_header(raw_hdr) if raw_hdr else None
    target_hdr = parsed_hdr[4] if parsed_hdr is not None else ""
    base_span = _pair_ints(src.get("baseSpan"))
    cand_span = _pair_ints(src.get("candidateSpan"))
    if not (target_hdr or (base_span is not None and cand_span is not None)):
        return None
    blocks = _split_unified_blocks(full_diff)
    if not blocks:
        return None
    if target_hdr:
        for b in blocks:
            if b[4] == target_hdr:
                return b[5]
    if base_span is not None and cand_span is not None:
        for old_s, old_c, new_s, new_c, _, btxt in blocks:
            if _span_contains(old_s, old_c, base_span[0], base_span[1]) and _span_contains(
                new_s, new_c, cand_span[0], cand_span[1]
            ):
                return btxt
    return None


def compact_clamped_hunks(
    facts: Mapping[str, Any],
    shared_diff_files: frozenset[str],
    *,
    full_diff_paths: frozenset[str] = frozenset(),
    bundle: Mapping[str, Any] | None = None,
) -> _d.Row:
    """Replace shared or clamped hunk ``diffText`` in invariant facts with full-diff pointers."""
    out = dict(facts)
    if not isinstance(hunks := out.get("hunks"), list):
        return out
    compacted: list[Any] = []
    for h in hunks:
        if not isinstance(h, Mapping):
            compacted.append(h)
            continue
        p = _d.sval(h, "path")
        clamped = is_diff_clamped(h, bundle)
        if p in shared_diff_files and (h.get("diffText") or clamped):
            compacted.append({**dict(h), "diffText": _SHARED_DIFF_PLACEHOLDER})
        elif clamped and p in full_diff_paths:
            compacted.append({**dict(h), "diffText": _FULL_DIFF_PLACEHOLDER})
        else:
            compacted.append(h)
    out["hunks"] = compacted
    return out


def resolve_invariant_hunk_diffs(
    iid: str,
    hunks: Sequence[Mapping[str, Any]],
    paths: Iterable[str],
    file_diffs: Mapping[str, str],
    *,
    bundle: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Build full per-path diffs for an invariant row, refusing clamped fallback diffs."""
    diffs = {p: full for p in sorted(set(paths)) if p and (full := _non_blank_diff(file_diffs, p))}
    for hunk in hunks:
        p = _d.sval(hunk, "path")
        if not p:
            continue
        if is_diff_clamped(hunk, bundle):
            full = _non_blank_diff(file_diffs, p)
            if not full or extract_hunk_block_from_diff(full, hunk) is None:
                _cfg.abort(
                    _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"stage2_invariants: clamped diffText for {iid} ({p!r}) has no full "
                    "stage0.file_diffs evidence",
                )
            diffs[p] = full
            continue
        if p not in diffs and isinstance(raw_txt := hunk.get("diffText"), str) and raw_txt.strip():
            diffs[p] = raw_txt
    return diffs


def resolve_stage2_hunk_diff(
    entry: Mapping[str, Any],
    path: str,
    diff_sources: tuple[Mapping[str, str], frozenset[str]],
    *,
    bundle: Mapping[str, Any] | None = None,
    subject: str = "",
) -> tuple[str, str, bool]:
    """Resolve hunk-scoped full diff text for an unexplained item, never preferring clamped text."""
    file_diffs, shared_diff_files = diff_sources
    if is_diff_clamped(entry, bundle):
        full = _non_blank_diff(file_diffs, path)
        scoped = extract_hunk_block_from_diff(full, entry) if full else None
        if not scoped:
            _cfg.abort(
                _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"stage2_unexplained: clamped diffText for {subject or path!r} ({path!r}) has no "
                "full stage0.file_diffs evidence",
            )
        shown = _SHARED_DIFF_PLACEHOLDER if path in shared_diff_files else scoped
        return scoped, shown, True
    raw_txt = entry.get("diffText")
    diff_txt = raw_txt.strip() if isinstance(raw_txt, str) else ""
    has_txt = bool(diff_txt)
    raw_d = diff_txt if has_txt else _non_blank_diff(file_diffs, path)
    shown = _SHARED_DIFF_PLACEHOLDER if not has_txt and path in shared_diff_files else raw_d
    return raw_d, shown, False


def knowledge_change_anchor_ids(facts: Mapping[str, Any] | None) -> list[str]:
    """Extract canonical entry IDs from ``added``, ``retired``, and ``reanchored`` facts."""
    if not isinstance(facts, Mapping):
        return []
    src = _d.as_map(facts.get("knowledgeChanges")) if "knowledgeChanges" in facts else facts
    ids: list[str] = []
    for key in _KNOWLEDGE_CHANGE_KEYS:
        for item in _d.as_maps(src.get(key)):
            if eid := _d.sval(item, "id") or _d.sval(item, "entryId"):
                ids.append(eid)
    return sorted(set(ids))


def required_cover_ids_from_anchors(
    kind: Any,
    anchors: Sequence[_d.Row],
    covering_classes: frozenset[str],
    *,
    facts: Mapping[str, Any] | None = None,
) -> list[str]:
    """Compute required cover entry IDs matching ``knowledge_gate.predicates.required_covers``."""
    kc = frozenset(_KNOWLEDGE_CHANGE_KEYS)
    req_classes = covering_classes | kc
    req = [
        k
        for e in anchors
        if (k := _d.sval(e, "id") or _d.sval(e, "entryId"))
        and (
            str(kind) == "stale_invariant"
            or (_d.sval(e, "entryClass") or _d.sval(e, "class")) in req_classes
            or _d.sval(e, "knowledgeChange") in kc
        )
    ]
    return sorted({*req, *(knowledge_change_anchor_ids(facts) if facts else ())})


def knowledge_change_anchor_paths(facts: Mapping[str, Any] | None) -> set[str]:
    """Extract source paths from ``added``, ``retired``, and ``reanchored`` anchor facts."""
    if not isinstance(facts, Mapping):
        return set()
    src = _d.as_map(facts.get("knowledgeChanges")) if "knowledgeChanges" in facts else facts
    paths: set[str] = set()
    for key in _KNOWLEDGE_CHANGE_KEYS:
        for item in _d.as_maps(src.get(key)):
            for cand in (
                _d.sval(item, "path"),
                _d.sval(_d.as_map(item.get("anchor")), "path"),
                _d.sval(_d.as_map(item.get("before")), "path"),
                _d.sval(_d.as_map(item.get("after")), "path"),
            ):
                if cand:
                    paths.add(cand)
    return paths


def as_onboarding_rel(doc: str, *, onboarding_relative: bool = False) -> str:
    """Normalize ``doc`` under ``onboarding/``, preserving nested ``onboarding/`` when explicit."""
    cleaned = doc.strip().lstrip("/")
    if not cleaned:
        return ""
    prefix = f"{ONBOARDING_ROOT}/"
    if onboarding_relative or not cleaned.startswith(prefix):
        return f"{prefix}{cleaned}"
    return cleaned


def onboarding_doc_to_card_rel(doc: str) -> str:
    """Prefix an onboarding-relative document path with ``onboarding/`` unconditionally."""
    return as_onboarding_rel(doc, onboarding_relative=True)


def sidecar_entry_card_rel(entry: Mapping[str, Any], *, memory_root: Path | None = None) -> str:
    """Resolve a ``referenceAnchors.bySidecar`` entry to its exact ``onboarding/...md`` path."""
    sc = _d.sval(entry, "sidecar").strip().lstrip("/")
    if sc.endswith(".json"):
        card = f"{sc[:-5]}.md"
        return card if card.startswith(f"{ONBOARDING_ROOT}/") else f"{ONBOARDING_ROOT}/{card}"
    doc = _d.sval(entry, "document").strip().lstrip("/")
    if not doc:
        return ""
    if doc.startswith(f"{ONBOARDING_ROOT}/"):
        if (
            memory_root is not None
            and inspect_confined_lstat(memory_root, f"{ONBOARDING_ROOT}/{doc}")
            is PathLstatState.REGULAR_FILE
        ):
            return f"{ONBOARDING_ROOT}/{doc}"
        return doc
    return f"{ONBOARDING_ROOT}/{doc}"


def _to_card_md(path: str) -> str:
    return f"{path[:-5]}.md" if path.endswith(".json") else path


def pass2_bad_card_rel(item: Any, fallback_cards: AbstractSet[str] = frozenset()) -> str:
    """Resolve a Pass-2 ``citation_fix`` failure entry to its exact ``onboarding/...md`` path."""
    if isinstance(item, str):
        raw = item.strip()
        if not raw:
            return ""
        pref = _to_card_md(onboarding_doc_to_card_rel(raw))
        norm = _to_card_md(as_onboarding_rel(raw))
        return pref if pref in fallback_cards and norm not in fallback_cards else norm
    m = _d.as_map(item)
    if raw := _d.sval(m, "sidecar") or _d.sval(m, "card") or _d.sval(m, "path"):
        pref = _to_card_md(onboarding_doc_to_card_rel(raw))
        norm = _to_card_md(as_onboarding_rel(raw))
        return pref if pref in fallback_cards and norm not in fallback_cards else norm
    if doc := _d.sval(m, "document"):
        return _to_card_md(onboarding_doc_to_card_rel(doc))
    return ""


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


def read_confined_untracked_diff(code_root: Path, rel_path: str) -> str | None:
    """Build a unified diff for a confined untracked file, never following symlinks."""
    return read_confined_recreated_diff(code_root, rel_path, base_text=None)


def _format_recreated_regular_diff(rel_path: str, leaf: Path, base_text: str | None) -> str | None:
    cand_text = leaf.read_text(encoding="utf-8", errors="replace")
    if base_text is None:
        lns = cand_text.splitlines()
        hdr = f"@@ -0,0 +1,{len(lns)} @@" if lns else "@@ -0,0 +0,0 @@"
        tail = (r"\ No newline at end of file",) if lns and not cand_text.endswith("\n") else ()
        return "\n".join(
            ["--- /dev/null", f"+++ b/{rel_path}", hdr, *(f"+{x}" for x in lns), *tail]
        )
    if base_text == cand_text:
        return None
    diff_lines = list(
        difflib.unified_diff(
            base_text.splitlines(keepends=True),
            cand_text.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
        )
    )
    if not diff_lines:
        return None
    out_lines = [
        ln[:-1] if ln.endswith("\n") else f"{ln}\n\\ No newline at end of file" for ln in diff_lines
    ]
    return "\n".join(out_lines)


def read_confined_recreated_diff(
    code_root: Path, rel_path: str, base_text: str | None
) -> str | None:
    """Build a confined unified diff for an untracked or staged-deleted/recreated file."""
    parts = _confined_rel_parts(rel_path)
    if parts is None:
        return None
    cur, early = _walk_confined_parents(code_root, parts[:-1])
    if early is not None:
        return None
    leaf = cur / parts[-1]
    mode, leaf_early = _lstat_mode(leaf)
    if leaf_early is not None or mode is None:
        return None
    if stat.S_ISLNK(mode):
        return (
            f"--- /dev/null\n+++ b/{rel_path}\n"
            "@@ -0,0 +1 @@\n+[untracked symlink (mode 120000); target not followed]"
        )
    return _format_recreated_regular_diff(rel_path, leaf, base_text) if stat.S_ISREG(mode) else None


def _walk_sidecar_parents(onb_root: Path, parents: Sequence[str]) -> tuple[Path | None, str | None]:
    cur = onb_root
    for seg in parents:
        cur = cur / seg
        try:
            mode = os.lstat(cur).st_mode
        except FileNotFoundError:
            return None, None
        except OSError as err:
            return None, f"cannot stat parent component {seg!r}: {err}"
        if stat.S_ISLNK(mode):
            return None, f"symlink component {seg!r} under onboarding/ is forbidden"
        if not stat.S_ISDIR(mode):
            return None, f"parent component {seg!r} under onboarding/ is not a directory"
    return cur, None


def _check_sidecar_leaf(onb_root: Path, leaf: Path, rel: str) -> tuple[Path | None, str | None]:
    try:
        leaf_mode = os.lstat(leaf).st_mode
    except FileNotFoundError:
        return None, None
    except OSError as err:
        return None, f"cannot stat sidecar {rel}.json: {err}"
    if stat.S_ISLNK(leaf_mode):
        return None, f"sidecar onboarding/{rel}.json is a symlink"
    if not stat.S_ISREG(leaf_mode):
        return None, f"sidecar onboarding/{rel}.json is not a regular file"
    try:
        resolved = leaf.resolve(strict=True)
        resolved.relative_to(onb_root)
    except (OSError, ValueError) as err:
        return None, f"sidecar onboarding/{rel}.json escapes onboarding root: {err}"
    return resolved, None


def _validate_sidecar_src(raw_src: str) -> tuple[tuple[str, ...] | None, str | None]:
    parts = (
        _confined_rel_parts(raw_src)
        if isinstance(raw_src, str) and raw_src == raw_src.strip()
        else None
    )
    if parts is None:
        return None, f"unsafe or invalid relative source path: {raw_src!r}"
    return parts, None


def confined_sidecar_under_root(onb_root: Path, raw_src: str) -> tuple[Path | None, str | None]:
    """Resolve ``<raw_src>.json`` under resolved ``onb_root`` without following any symlinks."""
    parts, path_err = _validate_sidecar_src(raw_src)
    if parts is None:
        return None, path_err
    parent, err = _walk_sidecar_parents(onb_root, parts[:-1])
    if parent is None:
        return None, err
    return _check_sidecar_leaf(onb_root, parent / f"{parts[-1]}.json", raw_src)


def _resolve_onboarding_root(memory_root: Path) -> tuple[Path | None, str | None]:
    onb_dir = memory_root / ONBOARDING_ROOT
    try:
        onb_mode = os.lstat(onb_dir).st_mode
    except FileNotFoundError:
        return None, None
    except OSError as err:
        return None, f"cannot stat onboarding root: {err}"
    if stat.S_ISLNK(onb_mode):
        return None, "onboarding root is a symlink"
    if not stat.S_ISDIR(onb_mode):
        return None, "onboarding root is not a directory"
    try:
        return onb_dir.resolve(strict=True), None
    except OSError as err:
        return None, f"cannot resolve onboarding root: {err}"


def resolve_confined_onboarding_sidecar(
    memory_root: Path, raw_src: str
) -> tuple[Path | None, str | None]:
    """Resolve ``memory_root/onboarding/<raw_src>.json`` with symlink and boundary confinement."""
    parts, path_err = _validate_sidecar_src(raw_src)
    if parts is None:
        return None, path_err
    onb_root, root_err = _resolve_onboarding_root(memory_root)
    if onb_root is None:
        return None, root_err
    return confined_sidecar_under_root(onb_root, raw_src)


def load_confined_onboarding_sidecar_json(memory_root: Path, raw_src: str) -> dict[str, Any] | None:
    """Read confined onboarding sidecar JSON, returning ``None`` iff absent and aborting on error."""
    sc_path, err = resolve_confined_onboarding_sidecar(memory_root, raw_src)
    if err is not None:
        _cfg.abort(
            _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"unsafe onboarding sidecar for {raw_src!r}: {err}",
        )
    if sc_path is None:
        return None
    rel_display = f"{ONBOARDING_ROOT}/{raw_src}.json"
    try:
        raw_text = sc_path.read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _cfg.abort(
            _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"unreadable or malformed onboarding sidecar {rel_display!r}: "
            f"{type(exc).__name__}: {exc}",
        )
    if not isinstance(parsed, dict):
        _cfg.abort(
            _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"malformed onboarding sidecar {rel_display!r}: expected JSON object, "
            f"got {type(parsed).__name__}",
        )
    return parsed
