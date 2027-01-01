"""Stage 2/3 typed identifier models and deterministic local handle allocator (0 regexes, 0 writes)."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agents_remember.models.knowledge_files.ids import RECORD_PREFIXES

from ..draft import HandoffDraft, Row, as_map, sval

_RECORD_PFXS: Final[frozenset[str]] = frozenset(RECORD_PREFIXES.values()) | frozenset({"CST"})


def _is_stored_id(value: str) -> bool:
    pfx, sep, body = value.partition("-")
    return bool(sep and pfx in _RECORD_PFXS and body and all(c.isalnum() for c in body))


class StoredId(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(min_length=1)

    @field_validator("id")
    @classmethod
    def _validate(cls, v: str) -> str:
        c = v.strip()
        if c.startswith(("handoff:", "membership:")) or not _is_stored_id(c):
            raise ValueError(f"invalid StoredId: {v!r}")
        return c

    @property
    def prefix(self) -> str:
        return self.id.partition("-")[0]


class ProposalRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    handle: str = Field(min_length=1)

    @field_validator("handle")
    @classmethod
    def _validate(cls, v: str) -> str:
        c = v.strip().removeprefix("handoff:")
        if not c or _is_stored_id(c) or any(ch.isspace() for ch in c):
            raise ValueError(f"invalid ProposalRef handle: {v!r}")
        return c

    def as_handoff_ref(self) -> str:
        return f"handoff:{self.handle}"


class EvidenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    scheme: Literal["code", "memory", "task"]
    path: str = Field(min_length=1)

    @field_validator("path")
    @classmethod
    def _validate(cls, v: str) -> str:
        c = v.strip()
        parts = c.split("/")
        if not c or "\\" in c or c.startswith("/") or any(s in ("", ".", "..") for s in parts):
            raise ValueError(f"EvidenceRef path must be relative POSIX: {v!r}")
        return c

    def render(self) -> str:
        return f"{self.scheme}:{self.path}"

    @classmethod
    def parse(cls, raw: str) -> EvidenceRef:
        scheme, sep, path = raw.strip().partition(":")
        if not sep:
            raise ValueError(f"EvidenceRef missing scheme prefix: {raw!r}")
        return cls.model_validate({"scheme": scheme, "path": path})


def _rw_token(val: str, amap: Mapping[str, str]) -> str:
    for pfx in ("membership:handoff:", "handoff:"):
        if val.startswith(pfx) and (tail := val[len(pfx) :]) in amap:
            return f"{pfx}{amap[tail]}"
    return val


def _extract_handle_seq(handle: str, tag: str) -> int:
    pfx = f"{tag}-"
    tail = handle.removeprefix(pfx) if handle.startswith(pfx) else ""
    return int(tail) if tail.isascii() and tail.isdigit() else 0


def _entry_owner(entry: Mapping[str, Any]) -> tuple[str, str]:
    if inv := sval(entry, "invariant_id") or sval(entry, "invariant"):
        return ("entry", f"inv:{inv}")
    return ("entry", f"new:{sval(entry, 'title')}")


def entry_owners_compatible(existing: tuple[str, str] | None, incoming: tuple[str, str]) -> bool:
    """Allow in-place edits (including title fixes) on an existing new-entry handle."""
    if existing is None:
        return False
    return existing == incoming or (
        existing[0] == "entry"
        and incoming[0] == "entry"
        and existing[1].startswith("new:")
        and incoming[1].startswith("new:")
    )


def _record_owner(record: Mapping[str, Any]) -> tuple[str, str]:
    if rid := sval(record, "id"):
        return ("record", f"id:{rid}")
    flds = as_map(record.get("fields"))
    disc = sval(record, "title") or next(
        (v for k in ("title", "name", "proposition") if (v := sval(flds, k))), ""
    )
    return ("record", f"{sval(record, 'kind')}:{disc}")


def owned_handoff_handles_for_subject(
    subject: str, entries: Sequence[Mapping[str, Any]], *, require_sidecar: bool = False
) -> frozenset[str]:
    if not subject:
        return frozenset()
    elig = [e for e in entries if not require_sidecar or e.get("target") or e.get("proofs")]
    if subject.startswith("handoff:"):
        author = subject.removeprefix("handoff:").strip()
        if author not in {
            k for e in entries if (k := sval(e, "id")) and not sval(e, "invariant_id")
        }:
            return frozenset()
        return frozenset(
            k
            for e in elig
            if (k := sval(e, "id")) and (k == author or sval(e, "invariant_id") == subject)
        )
    return frozenset(k for e in elig if (k := sval(e, "id")) and sval(e, "invariant_id") == subject)


class LocalHandleAllocator:
    """Allocates deterministic opaque local handles once per logical item, resumable across rounds."""

    def __init__(
        self,
        *,
        run_tag: str = "p",
        start_counter: int = 0,
        existing_map: Mapping[str, str] | None = None,
        reserved_handles: Sequence[str] = (),
        owners: Mapping[str, tuple[str, str]] | None = None,
    ) -> None:
        self._tag = "".join(c for c in run_tag if c.isalnum() or c in ("_", "-")) or "p"
        self._by_key = {k: ProposalRef(handle=v) for k, v in (existing_map or {}).items()}
        self._owners = {
            h.removeprefix("handoff:").strip(): (str(v[0]), str(v[1]))
            for h, v in (owners or {}).items()
            if h and h.strip()
        }
        res = {h.removeprefix("handoff:").strip() for h in reserved_handles if h and h.strip()}
        self._used = {r.handle for r in self._by_key.values()} | set(self._owners) | res
        seqs = [_extract_handle_seq(h, self._tag) for h in self._used]
        self._counter = max([start_counter, *seqs], default=0)

    @classmethod
    def from_draft(
        cls, draft: HandoffDraft, *, run_tag: str = "s3", state: Mapping[str, Any] | None = None
    ) -> LocalHandleAllocator:
        reserved = [
            *(k for e in draft.entries if (k := sval(e, "id"))),
            *(k for r in draft.records if (k := sval(r, "key"))),
        ]
        st = as_map(state)
        raw_map = {str(k): str(v) for k, v in as_map(st.get("byKey")).items() if k and v}
        owns = {
            str(k): (str(v[0]), str(v[1]))
            for k, v in as_map(st.get("owners")).items()
            if k and isinstance(v, (list, tuple)) and len(v) == 2
        }
        owns |= {k: _entry_owner(e) for e in draft.entries if (k := sval(e, "id"))}
        owns |= {
            k: _record_owner(r) for r in draft.records if (k := sval(r, "key") or sval(r, "id"))
        }
        return cls(
            run_tag=sval(st, "runTag", run_tag),
            start_counter=int(st.get("counter") or 0),
            existing_map=raw_map,
            reserved_handles=reserved,
            owners=owns,
        )

    def to_state(self) -> Row:
        by_k = {k: ref.handle for k, ref in sorted(self._by_key.items())}
        owns = {h: [k, o] for h, (k, o) in sorted(self._owners.items())}
        return {"runTag": self._tag, "counter": self._counter, "byKey": by_k, "owners": owns}

    def allocate(self, logical_key: str, *, owner: tuple[str, str] | None = None) -> ProposalRef:
        if not (key := logical_key.strip()):
            raise ValueError("logical_key must be non-empty")
        if existing := self._by_key.get(key):
            if owner is not None and existing.handle not in self._owners:
                self._owners[existing.handle] = owner
            return existing
        while True:
            self._counter += 1
            cand = f"{self._tag}-{self._counter:04d}"
            if cand not in self._used:
                ref = ProposalRef(handle=cand)
                self._by_key[key] = ref
                self._used.add(cand)
                if owner is not None:
                    self._owners[cand] = owner
                return ref

    def _bind_entries(
        self,
        scope: str,
        entries: Sequence[Mapping[str, Any]],
        *,
        allow_new_entry_title_update: bool = False,
    ) -> tuple[list[Row], dict[str, str]]:
        amap, bound_e = dict[str, str](), []
        for idx, raw_e in enumerate(entries):
            e, raw_id = copy.deepcopy(dict(raw_e)), sval(raw_e, "id", f"entry-{idx}")
            if raw_id in amap:
                raise ValueError(f"duplicate raw entry id {raw_id!r} in scope {scope!r}")
            own = _entry_owner(e)
            existing_own = self._owners.get(raw_id)
            reuse = raw_id in self._used and (
                entry_owners_compatible(existing_own, own)
                if allow_new_entry_title_update
                else existing_own == own
            )
            if reuse:
                self._owners[raw_id] = own
                amap[raw_id], e["id"] = raw_id, raw_id
                bound_e.append(e)
                continue
            disc = sval(e, "invariant_id") or sval(e, "invariant") or sval(e, "title")
            ekey = f"{scope}::{disc}::entry::{raw_id}" if disc else f"{scope}::entry::{raw_id}"
            ref = self.allocate(ekey, owner=own)
            amap[raw_id], e["id"] = ref.handle, ref.handle
            bound_e.append(e)
        return bound_e, amap

    def _bind_records(
        self, scope: str, records: Sequence[Mapping[str, Any]], amap: Mapping[str, str]
    ) -> list[Row]:
        recs, seen_raw = list[Row](), set[str]()
        for idx, raw_r in enumerate(records):
            r = copy.deepcopy(dict(raw_r))
            if rid := sval(r, "id"):
                sid = StoredId(id=rid)
                r["id"], r["key"] = sid.id, sid.id
            else:
                rkey = sval(r, "key", f"record-{idx}")
                if rkey in seen_raw:
                    raise ValueError(f"duplicate raw record key {rkey!r} in scope {scope!r}")
                seen_raw.add(rkey)
                own = _record_owner(r)
                kstr = (
                    f"{scope}::{own[1]}::record::{rkey}" if own[1] else f"{scope}::record::{rkey}"
                )
                reuse = rkey in self._used and self._owners.get(rkey) == own
                r["key"] = rkey if reuse else self.allocate(kstr, owner=own).handle
            if amap:
                if isinstance(r.get("entry"), str) and r["entry"] in amap:
                    r["entry"] = amap[r["entry"]]
                if isinstance(f := r.get("fields"), dict) and isinstance(
                    ms := f.get("members"), list
                ):
                    f["members"] = [_rw_token(m, amap) if isinstance(m, str) else m for m in ms]
            recs.append(r)
        return recs

    def _rewrite_cover(self, cov: Any, subj: str, amap: Mapping[str, str]) -> Any:
        if not (isinstance(cov, dict) and isinstance(cov.get("handoff"), str)):
            return cov
        raw_h = cov["handoff"]
        mapped = amap.get(raw_h, raw_h)
        if mapped != raw_h and self._owners.get(raw_h) == ("entry", f"inv:{subj}"):
            return cov
        return {**cov, "handoff": mapped}

    def bind_item_handles(
        self,
        scope: str,
        entries: Sequence[Mapping[str, Any]],
        records: Sequence[Mapping[str, Any]],
        history_rows: Sequence[Mapping[str, Any]],
        *,
        allow_new_entry_title_update: bool = False,
    ) -> tuple[list[Row], list[Row], list[Row], dict[str, str]]:
        bound_e, amap = self._bind_entries(
            scope, entries, allow_new_entry_title_update=allow_new_entry_title_update
        )
        recs = self._bind_records(scope, records, amap)
        hist = [copy.deepcopy(dict(h)) for h in history_rows]
        if amap:
            for h in hist:
                subj = sval(h, "subject")
                if isinstance(h.get("subject"), str):
                    h["subject"] = _rw_token(h["subject"], amap)
                if isinstance(covs := h.get("covers"), list):
                    h["covers"] = [self._rewrite_cover(c, subj, amap) for c in covs]
        return bound_e, recs, hist, amap
