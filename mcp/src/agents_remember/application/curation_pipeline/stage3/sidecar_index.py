"""Confined single-pass onboarding sidecar indexing and target extraction for Stage 3 (0 re)."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents_remember.memory_quality.converted_cards import is_overview
from agents_remember.models.knowledge_files.documents import ONBOARDING_ROOT, split_record_filename

from .. import bundle_gate as _bg
from .. import config as _cfg
from .. import draft as _d

_ENTRY_PREFIXES = ("RLZ-", "PRF-")
_ENTRY_ID_KEYS = ("entryId", "entry", "anchorId")
_FINDING_ID_KEYS = ("target_id", "subject", "item", "itemId", "id", "invariant", "invariantId")
_FACT_ENTRY_LIST_KEYS = (
    "entries",
    "anchors",
    "covers",
    "missingCovers",
    "requiredCovers",
    "staleAnchors",
    "unanchored",
)
_PATH_KEYS = ("path", "sourcePath", "file", "document", "sidecar", "card")
_ALL_ENTRY_NEEDLES = (b'"invariant"', b'"RLZ-"', b'"PRF-"')


def record_id_from_knowledge_path(raw_path: str) -> str:
    """Extract canonical record ID from ``knowledge/<subdir>/<id>[-slug].json`` or return empty."""
    parts = raw_path.strip().lstrip("/").split("/")
    if len(parts) != 3 or parts[0] != "knowledge" or not parts[2].endswith(".json"):
        return ""
    subdir, fname = parts[1], parts[2]
    try:
        rec_id, _, ext = split_record_filename(fname)
    except ValueError:
        stem = fname[:-5]
        pfx, sep, body = stem.partition("-")
        if (
            sep != "-"
            or not body
            or not body.isascii()
            or not body.isalnum()
            or _d.RECORD_SUBDIR_BY_PREFIX.get(pfx) != subdir
        ):
            return ""
        return stem
    if ext != "json" or _d.RECORD_SUBDIR_BY_PREFIX.get(rec_id.partition("-")[0]) != subdir:
        return ""
    return rec_id


def entry_id_from_where(where: str, *, allow_handoff: bool = False) -> str:
    """Extract the entry identifier from a ``where='entry <id>[.<field>]'`` refusal location."""
    raw = where.strip()
    if not raw.startswith("entry "):
        return ""
    tok = raw[6:].strip().partition(".")[0].partition(" ")[0].strip()
    if not tok:
        return ""
    if tok.startswith("handoff:"):
        return tok.removeprefix("handoff:").strip() if allow_handoff else ""
    return tok


def _norm_sidecar_src(raw: str) -> str:
    """Normalize a finding/sidecar path to a repo-relative source path idempotently."""
    cleaned = raw.strip().lstrip("/")
    if not cleaned or cleaned.startswith("knowledge/"):
        return ""
    if cleaned.startswith("onboarding:"):
        cleaned = cleaned.removeprefix("onboarding:").lstrip("/")
    elif cleaned.startswith("file:"):
        cleaned = cleaned.removeprefix("file:").split("@", 1)[0].lstrip("/")
    elif cleaned.startswith("hunk:") and "@" in cleaned and not cleaned.startswith("hunk:sha256:"):
        cleaned = cleaned.removeprefix("hunk:").split("@", 1)[0].lstrip("/")
    onb_prefix = f"{ONBOARDING_ROOT}/"
    if cleaned.startswith(onb_prefix) and cleaned.endswith((".json", ".md")):
        cleaned = cleaned.removeprefix(onb_prefix)
        cleaned = cleaned[:-5] if cleaned.endswith(".json") else cleaned[:-3]
    if not cleaned or cleaned == "overview" or cleaned.endswith("/overview"):
        return ""
    if is_overview(f"{ONBOARDING_ROOT}/{cleaned}.md") or cleaned.endswith("overview.index"):
        return ""
    return cleaned


def _collect_ids_from_list(raw: Any, entry_ids: set[str], paths: set[str]) -> None:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return
    for it in raw:
        if isinstance(it, str):
            val = it.strip()
            if val and not val.startswith("handoff:"):
                entry_ids.add(val)
        elif isinstance(it, Mapping):
            if eid := _d.sval(it, "id") or _d.sval(it, "entryId"):
                entry_ids.add(eid)
            for pk in ("path", "sourcePath", "file"):
                if p := _norm_sidecar_src(_d.sval(it, pk)):
                    paths.add(p)
            if p := _norm_sidecar_src(_d.sval(_d.as_map(it.get("anchor")), "path")):
                paths.add(p)


def _collect_src_paths(src: Mapping[str, Any], invs: set[str], paths: set[str]) -> None:
    for pk in _PATH_KEYS:
        raw_p = _d.sval(src, pk)
        if (rid := record_id_from_knowledge_path(raw_p)) and rid.startswith("INV-"):
            invs.add(rid)
        elif p := _norm_sidecar_src(raw_p):
            paths.add(p)


def _collect_src_targets(
    src: Mapping[str, Any], invs: set[str], eids: set[str], paths: set[str]
) -> None:
    for k in _FINDING_ID_KEYS:
        val = _d.sval(src, k).partition("#")[0]
        if val.startswith("INV-"):
            invs.add(val)
        elif val.startswith(_ENTRY_PREFIXES):
            eids.add(val)
        elif val.startswith(("onboarding:", "file:", "hunk:")) and (p := _norm_sidecar_src(val)):
            paths.add(p)
    for k in _ENTRY_ID_KEYS:
        if (val := _d.sval(src, k)) and not val.startswith("handoff:"):
            eids.add(val)
    if eid := entry_id_from_where(_d.sval(src, "where")):
        eids.add(eid)
    _collect_src_paths(src, invs, paths)


def _extract_one_finding_targets(f: Mapping[str, Any]) -> tuple[set[str], set[str], set[str]]:
    invs, eids, paths = set[str](), set[str](), set[str]()
    facts = _d.as_map(f.get("facts"))
    for src in (f, facts):
        _collect_src_targets(src, invs, eids, paths)
    for lk in _FACT_ENTRY_LIST_KEYS:
        _collect_ids_from_list(facts.get(lk), eids, paths)
    eids.update(_bg.knowledge_change_anchor_ids(facts))
    paths.update(
        np for p in _bg.knowledge_change_anchor_paths(facts) if (np := _norm_sidecar_src(p))
    )
    paths.update(
        p for h in _d.as_maps(facts.get("hunks")) if (p := _norm_sidecar_src(_d.sval(h, "path")))
    )
    paths.update(
        p
        for sp in facts.get("sources") or ()
        if isinstance(sp, str) and (p := _norm_sidecar_src(sp))
    )
    return invs, eids, paths


def _extract_finding_targets(
    findings: Sequence[Any], history_rows: Sequence[Mapping[str, Any]]
) -> tuple[set[str], set[str], set[str], set[str]]:
    inv_ids, entry_ids, unscoped_paths, hint_paths = set[str](), set[str](), set[str](), set[str]()
    for row in history_rows:
        if (s := _d.sval(row, "subject")).startswith("INV-"):
            inv_ids.add(s)
        _collect_ids_from_list(row.get("covers"), entry_ids, hint_paths)
    for f in _d.as_maps(findings):
        f_invs, f_eids, f_paths = _extract_one_finding_targets(f)
        inv_ids.update(f_invs)
        entry_ids.update(f_eids)
        hint_paths.update(f_paths)
        if not f_invs and not f_eids:
            unscoped_paths.update(f_paths)
    return inv_ids, entry_ids, unscoped_paths, hint_paths


def _entry_rows_from_sidecar(src_path: str, doc: Mapping[str, Any]) -> list[_d.Row]:
    display_path = _d.sval(doc, "path") or src_path
    out: list[_d.Row] = []
    for kind in ("realizes", "proves"):
        for item in _d.as_maps(doc.get(kind)):
            out.append({"path": display_path, "kind": kind, **item})
    return out


def _classify_dirent(ent: os.DirEntry[str]) -> str:
    try:
        if ent.is_symlink():
            return "skip"
        if ent.is_dir(follow_symlinks=False):
            return "dir"
        if (
            ent.is_file(follow_symlinks=False)
            and ent.name.endswith(".json")
            and ent.name != "overview.index.json"
        ):
            return "sidecar"
        return "skip"
    except FileNotFoundError:
        return "skip"
    except OSError as exc:
        _cfg.abort(
            _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"unreadable onboarding entry ({ent.path}): {exc}",
        )


def _iter_confined_sidecar_files(onb_root: Path) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    stack = [onb_root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = sorted(it, key=lambda e: e.name)
        except FileNotFoundError:
            continue
        except OSError as exc:
            _cfg.abort(
                _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"unreadable onboarding directory ({cur}): {exc}",
            )
        for ent in entries:
            kind = _classify_dirent(ent)
            if kind == "dir":
                stack.append(Path(ent.path))
            elif kind == "sidecar":
                src = Path(ent.path).relative_to(onb_root).as_posix().removesuffix(".json")
                found.append((src, Path(ent.path)))
    return found


def _scan_onboarding_sidecars(
    memory_root: Path, needles: tuple[bytes, ...], skip_srcs: set[str]
) -> list[tuple[str, Mapping[str, Any]]]:
    onb_dir = memory_root / ONBOARDING_ROOT
    try:
        mode = os.lstat(onb_dir).st_mode
    except FileNotFoundError:
        return []
    except OSError as exc:
        _cfg.abort(
            _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"unreadable onboarding root ({onb_dir}): {exc}",
        )
    if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
        return []
    onb_root = onb_dir.resolve(strict=True)
    matched: list[tuple[str, Mapping[str, Any]]] = []
    for src, path in _iter_confined_sidecar_files(onb_root):
        if src in skip_srcs:
            continue
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            _cfg.abort(
                _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"unreadable onboarding sidecar ({path}): {exc}",
            )
        if needles and not any(tok in raw for tok in needles):
            continue
        if (doc := _bg.load_confined_onboarding_sidecar_json(memory_root, src)) is not None:
            matched.append((src, doc))
    return matched


def validate_candidate_sidecars(memory_root: Path, candidate_paths: Iterable[str]) -> None:
    """Verify explicitly referenced candidate sidecar paths stay confined (aborts on symlink)."""
    for raw_p in sorted({p for p in candidate_paths if isinstance(p, str) and p != ""}):
        _, err = _bg.resolve_confined_onboarding_sidecar(memory_root, raw_p)
        if err is not None:
            _cfg.abort(
                _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"unsafe onboarding sidecar for {raw_p!r}: {err}",
            )


def _index_sidecar_owned(doc: Mapping[str, Any], by_inv: dict[str, set[str]]) -> None:
    for key in ("realizes", "proves"):
        for entry in _d.as_maps(doc.get(key)):
            if (iid := _d.sval(entry, "invariant")) and (eid := _d.sval(entry, "id")):
                by_inv.setdefault(iid, set()).add(eid)


def _remove_src_from_bucket(bucket: dict[str, list[_d.Row]], src: str) -> None:
    empty: list[str] = []
    for key, rows in bucket.items():
        kept = [r for r in rows if r.get("_src") != src]
        if kept:
            bucket[key] = kept
        else:
            empty.append(key)
    for key in empty:
        del bucket[key]


def _sidecar_srcs_from_entries(entries: Sequence[Mapping[str, Any]]) -> set[str]:
    srcs: set[str] = set()
    for entry in entries:
        for tgt in _d.as_maps(entry.get("target")):
            if p := _d.sval(tgt, "path").lstrip("/"):
                srcs.add(p)
        for prf in _d.as_maps(entry.get("proofs")):
            raw_t = prf.get("test")
            if isinstance(raw_t, str) and "::" in raw_t:
                if p := raw_t.partition("::")[0].strip().lstrip("/"):
                    srcs.add(p)
            elif isinstance(raw_t, Mapping) and (p := _d.sval(raw_t, "path").lstrip("/")):
                srcs.add(p)
    return srcs


@dataclass(slots=True)
class CommittedSidecarIndex:
    """Confined onboarding sidecar index supporting O(1)-per-round scans and incremental refresh."""

    by_inv: dict[str, list[_d.Row]] = field(default_factory=dict)
    by_entry_id: dict[str, list[_d.Row]] = field(default_factory=dict)
    by_path: dict[str, list[_d.Row]] = field(default_factory=dict)
    memory_root: Path | None = None
    complete: bool = False

    def _add_sidecar(self, src: str, doc: Mapping[str, Any]) -> None:
        rows = [{**row, "_src": src} for row in _entry_rows_from_sidecar(src, doc)]
        if not rows:
            return
        self.by_path.setdefault(src, []).extend(rows)
        for row in rows:
            if (rpath := _d.sval(row, "path")) and rpath != src:
                self.by_path.setdefault(rpath, []).append(row)
            if iid := _d.sval(row, "invariant"):
                self.by_inv.setdefault(iid, []).append(row)
            if eid := _d.sval(row, "id"):
                self.by_entry_id.setdefault(eid, []).append(row)

    def owned_ids_for(self, inv_id: str) -> frozenset[str]:
        return frozenset(eid for r in self.by_inv.get(inv_id, ()) if (eid := _d.sval(r, "id")))

    def refresh_paths(self, memory_root: Path, src_paths: Iterable[str]) -> None:
        """Incrementally refresh only touched sidecar paths without re-scanning onboarding/."""
        if self.memory_root != memory_root:
            self.complete = False
            return
        for src in sorted({p for p in src_paths if isinstance(p, str) and p != ""}):
            for bucket in (self.by_path, self.by_inv, self.by_entry_id):
                _remove_src_from_bucket(bucket, src)
            if (doc := _bg.load_confined_onboarding_sidecar_json(memory_root, src)) is not None:
                self._add_sidecar(src, doc)

    def refresh_from_write_reply(
        self, memory_root: Path, reply: Mapping[str, Any], entries: Sequence[Mapping[str, Any]]
    ) -> None:
        """Refresh sidecar entries written or removed by a committed handoff write."""
        srcs = _sidecar_srcs_from_entries(entries)
        onb_pfx = f"{ONBOARDING_ROOT}/"
        wm = _d.as_map(reply.get("writeManifest"))
        raw_paths = [
            *(reply.get("written") or ()),
            *(reply.get("removed") or ()),
            *(wm.get("written") or ()),
            *(wm.get("removed") or ()),
            *(_d.sval(e, "sidecar") for e in _d.as_maps(reply.get("entries"))),
        ]
        for raw in raw_paths:
            if (
                isinstance(raw, str)
                and raw.startswith(onb_pfx)
                and raw.endswith(".json")
                and not raw.endswith("overview.index.json")
            ):
                srcs.add(raw.removeprefix(onb_pfx).removesuffix(".json"))
        if srcs:
            self.refresh_paths(memory_root, srcs)

    @classmethod
    def scan_all(cls, memory_root: Path) -> CommittedSidecarIndex:
        """Perform one confined full-onboarding scan indexing all stored entry-bearing sidecars."""
        idx = cls(memory_root=memory_root, complete=True)
        for src, doc in _scan_onboarding_sidecars(memory_root, _ALL_ENTRY_NEEDLES, set()):
            idx._add_sidecar(src, doc)
        return idx

    @classmethod
    def build(
        cls,
        memory_root: Path,
        *,
        inv_ids: Iterable[str] = (),
        entry_ids: Iterable[str] = (),
        paths: Iterable[str] = (),
        candidate_paths: Iterable[str] = (),
    ) -> CommittedSidecarIndex:
        idx = cls(memory_root=memory_root)
        inv_set = {s for s in inv_ids if s}
        eid_set = {s for s in entry_ids if s}
        norm_paths = {p for raw in paths if (p := _norm_sidecar_src(raw))}
        lit_paths = {p for p in candidate_paths if isinstance(p, str) and p != ""}
        all_paths = norm_paths | lit_paths
        if not (inv_set or eid_set or all_paths):
            return idx
        loaded: set[str] = set()
        for src in sorted(all_paths):
            loaded.add(src)
            if (doc := _bg.load_confined_onboarding_sidecar_json(memory_root, src)) is not None:
                idx._add_sidecar(src, doc)
        if inv_set or eid_set:
            needles = tuple(tok.encode("utf-8") for tok in sorted(inv_set | eid_set))
            for src, doc in _scan_onboarding_sidecars(memory_root, needles, loaded):
                loaded.add(src)
                idx._add_sidecar(src, doc)
        return idx

    def select(
        self,
        inv_ids: Iterable[str],
        entry_ids: Iterable[str],
        unscoped_paths: Iterable[str],
    ) -> list[_d.Row]:
        out: dict[tuple[str, str, str], _d.Row] = {}
        candidates: list[_d.Row] = []
        for iid in inv_ids:
            candidates.extend(self.by_inv.get(iid, ()))
        for eid in entry_ids:
            candidates.extend(self.by_entry_id.get(eid, ()))
        for p in unscoped_paths:
            candidates.extend(self.by_path.get(p, ()))
        for row in candidates:
            key = (_d.sval(row, "path"), _d.sval(row, "kind"), _d.sval(row, "id"))
            if key not in out:
                out[key] = {k: v for k, v in row.items() if k != "_src"}
        return [out[k] for k in sorted(out)]


def scan_owned_entries_by_invariant(
    memory_root: Path,
    inv_ids: Iterable[str],
    candidate_paths: Iterable[str] = (),
    *,
    sidecar_index: CommittedSidecarIndex | None = None,
) -> dict[str, frozenset[str]]:
    """Collect stored ``RLZ-*``/``PRF-*`` IDs per ``INV-*`` from candidate and untouched sidecars."""
    want = sorted({i.strip() for i in inv_ids if isinstance(i, str) and i.strip()})
    if not want:
        return {}
    if sidecar_index is not None and sidecar_index.complete:
        validate_candidate_sidecars(memory_root, candidate_paths)
        return {iid: owned for iid in want if (owned := sidecar_index.owned_ids_for(iid))}
    by_inv: dict[str, set[str]] = {}
    loaded: set[str] = set()
    for raw_p in sorted({p for p in candidate_paths if isinstance(p, str) and p != ""}):
        doc = _bg.load_confined_onboarding_sidecar_json(memory_root, raw_p)
        loaded.add(raw_p)
        if doc is not None:
            _index_sidecar_owned(doc, by_inv)
    needles = tuple(i.encode("utf-8") for i in want)
    for _, doc in _scan_onboarding_sidecars(memory_root, needles, loaded):
        _index_sidecar_owned(doc, by_inv)
    return {k: frozenset(v) for k, v in by_inv.items()}


def build_committed_sidecar_index(
    memory_root: Path,
    findings: Sequence[Any],
    history_rows: Sequence[Mapping[str, Any]] = (),
    *,
    candidate_paths: Sequence[str] = (),
) -> CommittedSidecarIndex:
    """Build one confined sidecar index covering all failing subjects/anchors in ``findings``."""
    inv_ids, entry_ids, unscoped_paths, hint_paths = _extract_finding_targets(
        findings, history_rows
    )
    return CommittedSidecarIndex.build(
        memory_root,
        inv_ids=inv_ids,
        entry_ids=entry_ids,
        paths=unscoped_paths | hint_paths,
        candidate_paths=candidate_paths,
    )


def load_affected_sidecar_entries(
    memory_root: Path,
    findings: Sequence[Any],
    history_rows: Sequence[Mapping[str, Any]],
    *,
    candidate_paths: Sequence[str] = (),
    sidecar_index: CommittedSidecarIndex | None = None,
) -> list[_d.Row]:
    """Load committed stored sidecar entries for failing subjects, anchors, or sidecar paths."""
    inv_ids, entry_ids, unscoped_paths, hint_paths = _extract_finding_targets(
        findings, history_rows
    )
    if not (inv_ids or entry_ids or unscoped_paths):
        return []
    index = sidecar_index
    if index is None:
        index = CommittedSidecarIndex.build(
            memory_root,
            inv_ids=inv_ids,
            entry_ids=entry_ids,
            paths=unscoped_paths | hint_paths,
            candidate_paths=candidate_paths,
        )
    else:
        validate_candidate_sidecars(memory_root, unscoped_paths | hint_paths | set(candidate_paths))
    return index.select(inv_ids, entry_ids, unscoped_paths)
