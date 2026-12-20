"""Transactional card/sidecar write execution boundary for the curation pipeline (0 regexes)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agents_remember.errors import CardAuthoringError
from agents_remember.kernel.atomic_write import atomic_write_bytes, atomic_write_text
from agents_remember.memory.conversion import card_authoring as _ca
from agents_remember.memory_quality.converted_cards import card_sidecar_path
from agents_remember.models.curation_pipeline.contracts import WriteManifest

from .draft import as_map, read_json_dict
from .stage1.renderer import CardApplyPlan, resolve_confined_card_path

if TYPE_CHECKING:
    from .worktree_tx import MemoryTransaction


@dataclass(frozen=True, slots=True)
class CardApplyResult:
    ok: bool
    manifest: WriteManifest
    changed_md: bool = False
    changed_sidecar: bool = False
    new_unresolved: tuple[tuple[str, str], ...] = ()
    error: str | None = None


@contextmanager
def shared_card_authoring_scope(code_root: Path) -> Iterator[Any]:
    """Share one lazy code-tree inventory across all cards applied in a stage or repair run."""
    with _ca.authoring_code_scope(code_root) as scope:
        yield scope


def read_card_pair_bytes(memory_root: Path, card_rel: str) -> tuple[bytes | None, bytes | None]:
    cp = resolve_confined_card_path(memory_root, card_rel)
    sp = memory_root / card_sidecar_path(card_rel)
    return (cp.read_bytes() if cp.is_file() else None, sp.read_bytes() if sp.is_file() else None)


def restore_card_pair_bytes(
    memory_root: Path, card_rel: str, snapshot: tuple[bytes | None, bytes | None]
) -> None:
    cp = resolve_confined_card_path(memory_root, card_rel)
    sp = memory_root / card_sidecar_path(card_rel)
    for path, payload in ((cp, snapshot[0]), (sp, snapshot[1])):
        if payload is None:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(path, payload)


def sidecar_unresolved_targets(memory_root: Path, card_rel: str) -> set[tuple[str, str]]:
    refs = as_map(read_json_dict(memory_root / card_sidecar_path(card_rel)).get("references"))
    return {
        (str(k), json.dumps(t, sort_keys=True, ensure_ascii=False))
        for k, rv in refs.items()
        if isinstance(rv, dict)
        for t in (rv.get("targets") or ())
        if isinstance(t, dict) and t.get("kind") == "unresolved"
    }


def write_card_markdown(
    memory_root: Path, card_rel: str, text: str, *, tx: MemoryTransaction | None = None
) -> WriteManifest:
    tgt = resolve_confined_card_path(memory_root, card_rel)
    tgt.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(tgt, text)
    if tx is not None:
        tx.record_authorized_effects(paths=(card_rel,))
    return WriteManifest(written=(card_rel,))


def delete_card_pair(
    memory_root: Path, card_rel: str, *, tx: MemoryTransaction | None = None
) -> WriteManifest:
    cp, sc_rel = resolve_confined_card_path(memory_root, card_rel), card_sidecar_path(card_rel)
    removed = [
        rel
        for p, rel in ((cp, card_rel), (memory_root / sc_rel, sc_rel))
        if p.is_file() and (p.unlink() or True)
    ]
    if tx is not None and removed:
        tx.record_authorized_effects(paths=removed)
    return WriteManifest(removed=tuple(removed))


def _apply_note_revisions(
    mem: Path,
    plan: CardApplyPlan,
    author: str,
    tx: MemoryTransaction | None,
    allowed_note_refs: frozenset[int] | None = None,
) -> list[str]:
    if allowed_note_refs is not None and (
        extra := sorted({e.ref for e in plan.revise_notes} - allowed_note_refs)
    ):
        raise _ca.NoteRevisionRefused(
            "unrequested-ref", f"{plan.card_rel} revise_notes outside allowed refs {extra}"
        )
    written: list[str] = []
    for ed in plan.revise_notes:
        sp = mem / plan.sidecar_rel
        if not sp.is_file():
            raise _ca.NoteRevisionRefused(
                "sidecar-absent", f"{plan.sidecar_rel} missing for [{ed.ref}]"
            )
        dig = hashlib.sha256(sp.read_bytes()).hexdigest()
        nr = _ca.NoteRevision(mem, plan.card_rel, ed.ref, ed.note, dig, author)
        rev = _ca.revise_reference_note(nr, dry_run=False)
        if wp := tuple(str(p) for p in (as_map(rev.get("writeManifest")).get("written") or ())):
            written.extend(wp)
            if tx is not None:
                tx.record_authorized_effects(paths=wp)
    return written


@dataclass(frozen=True, slots=True)
class NoteConfinement:
    allowed_note_refs: frozenset[int] | None = None
    note_only: bool = False


def _check_note_ref_entries(
    pre_r: Mapping[str, Any], post_r: Mapping[str, Any], conf: NoteConfinement
) -> str | None:
    if conf.note_only and set(pre_r) != set(post_r):
        return f"note-only revision changed reference key set: {sorted(set(post_r) ^ set(pre_r))}"
    allow_k = {str(n) for n in (conf.allowed_note_refs or ())}
    for k in sorted(pre_r):
        if k not in post_r:
            return f"unrequested removal of reference [{k}]"
        pv, nv = as_map(pre_r.get(k)), as_map(post_r.get(k))
        if k not in allow_k and pv != nv:
            return f"unrequested reference [{k}] was modified"
        if k in allow_k and {fk: fv for fk, fv in pv.items() if fk != "note"} != {
            fk: fv for fk, fv in nv.items() if fk != "note"
        }:
            return f"note revision mutated non-note fields on reference [{k}]"
    return None


def _verify_note_confinement(
    snap: tuple[bytes | None, bytes | None],
    post: tuple[bytes | None, bytes | None],
    conf: NoteConfinement,
) -> str | None:
    if not conf.note_only and conf.allowed_note_refs is None:
        return None
    if conf.note_only and post[0] != snap[0]:
        return "note-only revision mutated card markdown bytes"
    pre_d = json.loads(snap[1].decode("utf-8")) if snap[1] else {}
    post_d = json.loads(post[1].decode("utf-8")) if post[1] else {}
    if conf.note_only and {k: v for k, v in pre_d.items() if k != "references"} != {
        k: v for k, v in post_d.items() if k != "references"
    }:
        return "note-only revision mutated sidecar outside references"
    return _check_note_ref_entries(
        as_map(pre_d.get("references")), as_map(post_d.get("references")), conf
    )


def apply_card_plan(
    memory_root: Path,
    code_root: Path,
    plan: CardApplyPlan,
    *,
    author: str,
    tx: MemoryTransaction | None = None,
) -> CardApplyResult:
    conf = NoteConfinement(plan.allowed_note_refs, plan.note_only)
    if plan.action == "unchanged" or not plan.changed:
        return CardApplyResult(True, WriteManifest())
    if conf.note_only and (
        plan.action != "update"
        or plan.rendered_markdown is not None
        or plan.add_citations
        or plan.withdraw_refs
    ):
        return CardApplyResult(False, WriteManifest(), error="note-only apply forbids card edits")
    if plan.action == "delete":
        m = delete_card_pair(memory_root, plan.card_rel, tx=tx)
        return CardApplyResult(True, m, plan.card_rel in m.removed, plan.sidecar_rel in m.removed)
    snap = read_card_pair_bytes(memory_root, plan.card_rel)
    pre_u, written = sidecar_unresolved_targets(memory_root, plan.card_rel), []
    try:
        if plan.rendered_markdown is not None:
            m_md = write_card_markdown(memory_root, plan.card_rel, plan.rendered_markdown, tx=tx)
            written.extend(m_md.written)
        if plan.add_citations or plan.withdraw_refs:
            auth = _ca.author_structured_references(
                memory_root, code_root, plan.card_rel, plan.add_citations, dry_run=False
            )
            written.extend(auth.written)
            if tx is not None and auth.written:
                tx.record_authorized_effects(paths=auth.written)
        written.extend(_apply_note_revisions(memory_root, plan, author, tx, conf.allowed_note_refs))
        new_u = tuple(sorted(sidecar_unresolved_targets(memory_root, plan.card_rel) - pre_u))
        post = read_card_pair_bytes(memory_root, plan.card_rel)
        cerr = None if new_u else _verify_note_confinement(snap, post, conf)
        if new_u or cerr:
            restore_card_pair_bytes(memory_root, plan.card_rel, snap)
            return CardApplyResult(
                False,
                WriteManifest(),
                new_unresolved=new_u,
                error=cerr or f"new unresolved targets: {list(new_u)}",
            )
    except (CardAuthoringError, _ca.NoteRevisionRefused, ValueError, OSError) as err:
        restore_card_pair_bytes(memory_root, plan.card_rel, snap)
        return CardApplyResult(False, WriteManifest(), error=str(err))
    wm = WriteManifest(written=tuple(dict.fromkeys(written)))
    return CardApplyResult(True, wm, post[0] != snap[0], post[1] != snap[1])
