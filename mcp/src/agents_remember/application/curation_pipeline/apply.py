"""Transactional card/sidecar write execution boundary for the curation pipeline (0 regexes)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agents_remember.errors import CardAuthoringError
from agents_remember.kernel.atomic_write import atomic_write_bytes, atomic_write_text
from agents_remember.memory.conversion import card_authoring as _ca
from agents_remember.memory_quality.converted_cards import card_sidecar_path
from agents_remember.models.curation_pipeline.contracts import WriteManifest
from agents_remember.models.knowledge_files.documents import ONBOARDING_ROOT
from agents_remember.worktrees.modules import onboarding_trace as _ot

from . import config as _cfg
from .draft import as_map, git_run, read_json_dict
from .lease import shield_sigterm
from .stage1.renderer import CardApplyPlan, canonical_card_paths, resolve_confined_card_path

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
    error_kind: str = ""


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


def _resolve_confined_pair_paths(memory_root: Path, card_rel: str) -> tuple[str, Path, str, Path]:
    norm_card, sc_rel = canonical_card_paths(card_rel)
    onb = (memory_root / ONBOARDING_ROOT).resolve()
    raw_cp, raw_sp = memory_root / norm_card, memory_root / sc_rel
    for label, raw in (("card", raw_cp), ("sidecar", raw_sp)):
        if raw.is_symlink():
            raise ValueError(f"refusing symlink {label} path: {raw.name!r}")
    cp = resolve_confined_card_path(memory_root, norm_card)
    sp = raw_sp.resolve()
    if not sp.is_relative_to(onb):
        raise ValueError(f"sidecar path escapes onboarding root: {sc_rel!r}")
    return norm_card, cp, sc_rel, sp


def _read_regular_bytes_optional(path: Path) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"card delete target is not a regular file: {path.name!r}")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read()
    finally:
        if fd >= 0:
            os.close(fd)


def delete_card_pair(
    memory_root: Path, card_rel: str, *, tx: MemoryTransaction | None = None
) -> WriteManifest:
    norm_card, cp, sc_rel, sp = _resolve_confined_pair_paths(memory_root, card_rel)
    snapshots: list[tuple[Path, str, bytes]] = []
    for path, rel in ((cp, norm_card), (sp, sc_rel)):
        if (data := _read_regular_bytes_optional(path)) is not None:
            snapshots.append((path, rel, data))
    unlinked: list[tuple[Path, str, bytes]] = []
    with shield_sigterm():
        try:
            for path, rel, data in snapshots:
                path.unlink()
                unlinked.append((path, rel, data))
            removed = tuple(rel for _, rel, _ in unlinked)
            if tx is not None and removed:
                tx.record_authorized_effects(paths=removed)
        except BaseException as unlink_err:
            with shield_sigterm(raise_on_exit=False):
                for path, _rel, data in reversed(unlinked):
                    try:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        atomic_write_bytes(path, data)
                    except OSError as restore_err:
                        if isinstance(unlink_err, OSError):
                            raise OSError(
                                f"delete_card_pair failed ({unlink_err}) and rollback restore "
                                f"failed ({restore_err})"
                            ) from unlink_err
            raise
    return WriteManifest(removed=removed)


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


def _run_card_writes(
    memory_root: Path,
    code_root: Path,
    plan: CardApplyPlan,
    author: str,
    tx: MemoryTransaction | None,
) -> list[str]:
    written: list[str] = []
    if plan.rendered_markdown is not None:
        m_md = write_card_markdown(memory_root, plan.card_rel, plan.rendered_markdown, tx=tx)
        written.extend(m_md.written)
    if plan.add_citations or plan.withdraw_refs:
        prot = frozenset(e.ref for e in plan.revise_notes)
        with _ca.protected_note_refs(prot):
            auth = _ca.author_structured_references(
                memory_root, code_root, plan.card_rel, plan.add_citations, dry_run=False
            )
        written.extend(auth.written)
        if tx is not None and auth.written:
            tx.record_authorized_effects(paths=auth.written)
    written.extend(_apply_note_revisions(memory_root, plan, author, tx, plan.allowed_note_refs))
    return written


def _apply_error_kind(err: Exception) -> str:
    if isinstance(err, OSError):
        return "io"
    if isinstance(err, (CardAuthoringError, _ca.NoteRevisionRefused)):
        return "mcp_refusal"
    return "plan"


def _apply_delete_plan(
    memory_root: Path, plan: CardApplyPlan, *, tx: MemoryTransaction | None = None
) -> CardApplyResult:
    try:
        m = delete_card_pair(memory_root, plan.card_rel, tx=tx)
    except (ValueError, OSError) as err:
        return CardApplyResult(
            False, WriteManifest(), error=str(err), error_kind=_apply_error_kind(err)
        )
    norm_card, norm_sc = canonical_card_paths(plan.card_rel)
    return CardApplyResult(True, m, norm_card in m.removed, norm_sc in m.removed)


def apply_card_plan(
    memory_root: Path,
    code_root: Path,
    plan: CardApplyPlan,
    *,
    author: str,
    tx: MemoryTransaction | None = None,
) -> CardApplyResult:
    if plan.action == "unchanged" or not plan.changed:
        return CardApplyResult(True, WriteManifest())
    if plan.note_only and (
        plan.action != "update"
        or plan.rendered_markdown is not None
        or plan.add_citations
        or plan.withdraw_refs
    ):
        return CardApplyResult(
            False, WriteManifest(), error="note-only apply forbids card edits", error_kind="plan"
        )
    if plan.action == "delete":
        return _apply_delete_plan(memory_root, plan, tx=tx)
    snap = read_card_pair_bytes(memory_root, plan.card_rel)
    pre_u = sidecar_unresolved_targets(memory_root, plan.card_rel)
    try:
        written = _run_card_writes(memory_root, code_root, plan, author, tx)
        new_u = tuple(sorted(sidecar_unresolved_targets(memory_root, plan.card_rel) - pre_u))
        post = read_card_pair_bytes(memory_root, plan.card_rel)
        if new_u:
            restore_card_pair_bytes(memory_root, plan.card_rel, snap)
            return CardApplyResult(
                False,
                WriteManifest(),
                new_unresolved=new_u,
                error=f"new unresolved targets: {list(new_u)}",
                error_kind="mcp_refusal",
            )
    except (CardAuthoringError, _ca.NoteRevisionRefused, ValueError, OSError) as err:
        restore_card_pair_bytes(memory_root, plan.card_rel, snap)
        return CardApplyResult(
            False, WriteManifest(), error=str(err), error_kind=_apply_error_kind(err)
        )
    wm = WriteManifest(written=tuple(dict.fromkeys(written)))
    return CardApplyResult(True, wm, post[0] != snap[0], post[1] != snap[1])


def format_card_failures_detail(stage: str, res: Any) -> str:
    failed = "; ".join(f"{c}: {e}" for c, e in sorted(res.card_failures.items()))
    pairs = (
        ("edited", res.edited_cards),
        ("created", res.created_cards),
        ("deleted", res.deleted_cards),
    )
    edits = ", ".join(f"{lbl}={sorted(vals)}" for lbl, vals in pairs if vals)
    return f"{stage}: card failure(s): {failed}" + (f" | scratch_edits {edits}" if edits else "")


def abort_on_card_failures(stage: str, res: Any) -> None:
    if not res.card_failures:
        return
    all_schema = all(res.card_failure_kinds.get(c) == "schema" for c in res.card_failures)
    reason = _cfg.StopReason.LLM_SCHEMA_INVALID if all_schema else _cfg.StopReason.GATE_FAILED
    _cfg.abort(reason, format_card_failures_detail(stage, res))


def is_counted_card_change(
    mem: Path,
    crel: str,
    pre_b: dict[str, tuple[bytes | None, bytes | None]],
    facts: Any,
) -> bool:
    if "countedChange" in facts:
        return bool(facts["countedChange"])
    sc = card_sidecar_path(crel)
    if (mem / ".git").exists():
        p1, p2 = (
            git_run(mem, "show", f"HEAD:{crel}", timeout=15),
            git_run(mem, "show", f"HEAD:{sc}", timeout=15),
        )
        bm = p1.stdout if p1.returncode == 0 else None
        bs = p2.stdout if p2.returncode == 0 else None
    else:
        bm, bs = None, None
    if bm is None and bs is None:
        bm, bs = pre_b.get(crel, (None, None))
    cm, cs = read_card_pair_bytes(mem, crel)
    return _ot.counted_change({crel: bm, sc: bs}, {crel: cm, sc: cs}, crel, sc)


def summarize_oversized_diff(path: str, diff_text: str) -> str:
    lns = diff_text.splitlines()
    add = sum(1 for x in lns if x.startswith("+") and not x.startswith("+++ "))
    rem = sum(1 for x in lns if x.startswith("-") and not x.startswith("--- "))
    hdr = "\n".join([x for x in lns if x.startswith(("+++ ", "--- ", "@@ "))][:20])
    return f"[oversized diff summarized for {path}: +{add}/-{rem} lines]\n{hdr}"


def collect_card_source_diffs(
    tr: Any, ref: Any, file_diffs: dict[str, str], *, is_ov: bool, src_path: str
) -> dict[str, str]:
    cands: set[str] = set() if is_ov else {src_path}
    facts = as_map(as_map(tr).get("facts"))
    if src := str(facts.get("sourcePath") or "").strip():
        cands.add(src)
    raw_srcs = (*(facts.get("sources") or ()), *as_map(facts.get("sourceBlobs")))
    cands.update(s.strip() for s in raw_srcs if isinstance(s, str) and s.strip())
    for a in as_map(ref).get("judgmentAnchors") or ():
        if isinstance(a, dict) and (p := str(a.get("path") or "").strip()):
            cands.add(p)
    return {p: file_diffs[p] for p in sorted(cands) if p in file_diffs}
