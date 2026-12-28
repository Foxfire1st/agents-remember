"""Fail-closed validation of Reviewer-to-Curator RepairDirectives against candidateTree."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from agents_remember.errors import DirectiveValidationError
from agents_remember.kernel.git_command import read_git_blobs_bytes, read_git_tree_bytes, run_git
from agents_remember.kernel.git_preparation import GitPreparationError, require_git_object_id
from agents_remember.models.curation_pipeline.contracts import RepairDirective
from agents_remember.models.knowledge_files import ids as id_mod
from agents_remember.models.knowledge_files.canonical import parse_json
from agents_remember.models.knowledge_files.documents import KNOWLEDGE_ROOT, ONBOARDING_ROOT
from agents_remember.tasks.route_review import AddedFinding, ReviewFinding

_CROCK: Final = frozenset(id_mod.CROCKFORD_ALPHABET)
_RECS: Final = frozenset({"INV", "FAM", "DPD", "DEC", "WKN", "ASM", "CST", "PPK", "FCL"})
_H_PFX: Final = ("onboarding:", "hunk:", "file:", "reconsider:", "planned:")
_H_DIR: Final = f"{KNOWLEDGE_ROOT}/history/"
_LENS: Final = (id_mod.MINTED_BODY_LENGTH, id_mod.DERIVED_BODY_LENGTH)


def validate_memory_block_directives(
    findings: Sequence[ReviewFinding | AddedFinding],
    *,
    candidate_tree: str | None,
    memory_root: Path | None,
) -> None:
    if not findings:
        return
    checks: list[tuple[str, RepairDirective]] = []
    for f in findings:
        if not f.directives:
            raise DirectiveValidationError(f"finding {f.findingId!r} requires directives")
        checks.extend((f.findingId, d) for d in f.directives if _check_grammar(f.findingId, d))
    tree = _load_tree(candidate_tree, memory_root)
    if checks and memory_root is not None:
        _check_tree(checks, tree, memory_root)


def _is_onb(t: str) -> bool:
    ps = t.split("/")
    bad = "\\" in t or "\x00" in t or t.startswith("/") or t.endswith("/")
    return not bad and len(ps) > 1 and ps[0] == ONBOARDING_ROOT and not ({"", ".", ".."} & set(ps))


def _check_grammar(fid: str, d: RepairDirective) -> bool:
    act, tgt = d.action, d.target
    if act in {"edit_card", "delete_card", "revise_note"}:
        if not (_is_onb(tgt) and tgt.endswith(".md")):
            raise DirectiveValidationError(f"{fid}: {act} {tgt!r} must be onboarding/**/*.md")
        return act != "edit_card"
    pfx, sep, body = tgt.partition("-")
    ok = bool(sep) and len(body) in _LENS and set(body) <= _CROCK
    if act in {"update_record", "rejudge_invariant"}:
        if ok and pfx in (frozenset({"INV"}) if act == "rejudge_invariant" else _RECS):
            return False
        raise DirectiveValidationError(f"{fid}: {act} {tgt!r} is not a canonical ID")
    if act == "update_history":
        if ok and pfx == "ROW":
            return True
        if any(tgt.startswith(p) and tgt[len(p) :].strip() for p in _H_PFX):
            return False
        raise DirectiveValidationError(f"{fid}: invalid update_history target {tgt!r}")
    if tgt == "*" or (_is_onb(tgt) and tgt.endswith("/overview.index.json")):
        return False
    raise DirectiveValidationError(f"{fid}: invalid refresh_route_index target {tgt!r}")


def _load_tree(oid: str | None, root: Path | None) -> dict[str, str]:
    if oid is None or root is None:
        raise DirectiveValidationError("blocking memory directives require candidateTree and repo")
    try:
        require_git_object_id(oid)
        kind = run_git(root, ["cat-file", "-t", oid])
        if kind.returncode != 0 or kind.stdout.strip() != "tree":
            raise DirectiveValidationError(f"candidateTree {oid!r} must be a git tree object")
        raw = read_git_tree_bytes(root, oid)
    except DirectiveValidationError:
        raise
    except (GitPreparationError, OSError, ValueError) as exc:
        raise DirectiveValidationError(f"cannot read candidateTree {oid!r}") from exc
    return {
        pb.decode("utf-8", errors="surrogateescape"): ps[2]
        for entry in raw.split(b"\x00")
        for hdr, sep, pb in (entry.partition(b"\t"),)
        if sep and len(ps := hdr.decode("ascii").split(" ")) == 3 and ps[1] == "blob"
    }


def _needed(
    checks: Sequence[tuple[str, RepairDirective]], tree: Mapping[str, str]
) -> tuple[list[str], list[str]]:
    oids: set[str] = set()
    for fid, d in checks:
        if d.action in {"delete_card", "revise_note"} and d.target not in tree:
            raise DirectiveValidationError(f"{fid}: {d.action} target {d.target!r} absent")
        if d.action == "revise_note":
            if (sc := f"{d.target[:-3]}.json") not in tree:
                raise DirectiveValidationError(f"{fid}: sidecar {sc!r} absent")
            oids.add(tree[sc])
    need_h = any(d.action == "update_history" for _, d in checks)
    hist = [
        p
        for p in tree
        if need_h and p.startswith(_H_DIR) and p.endswith(".json") and "converted-reviews" not in p
    ]
    return sorted(oids | {tree[p] for p in hist}), hist


def _check_tree(
    checks: Sequence[tuple[str, RepairDirective]], tree: Mapping[str, str], root: Path
) -> None:
    oids, hist = _needed(checks, tree)
    try:
        blobs: Mapping[str, bytes] = read_git_blobs_bytes(root, oids) if oids else {}
    except (GitPreparationError, OSError, ValueError) as exc:
        raise DirectiveValidationError(f"cannot read candidateTree blobs: {exc}") from exc
    rows = _hist_rows(hist, tree, blobs) if hist else set()
    cache: dict[str, Mapping[str, object]] = {}
    for fid, d in checks:
        if d.action == "revise_note":
            if (sc := f"{d.target[:-3]}.json") not in cache:
                cache[sc] = _sidecar_refs(fid, sc, blobs.get(tree[sc]))
            if miss := [n for n in d.refNumbers if str(n) not in cache[sc]]:
                raise DirectiveValidationError(f"{fid}: revise_note refs {miss} absent in {sc!r}")
        elif d.action == "update_history" and d.target not in rows:
            raise DirectiveValidationError(f"{fid}: history row {d.target!r} absent")


def _sidecar_refs(fid: str, sc: str, raw: bytes | None) -> Mapping[str, object]:
    try:
        doc = parse_json(raw.decode("utf-8")) if raw is not None else None
    except (UnicodeDecodeError, ValueError) as exc:
        raise DirectiveValidationError(f"{fid}: sidecar {sc!r} invalid JSON") from exc
    r = doc.get("references") if isinstance(doc, Mapping) else None
    return r if isinstance(r, Mapping) else {}


def _hist_rows(
    paths: Sequence[str], tree: Mapping[str, str], blobs: Mapping[str, bytes]
) -> set[str]:
    out: set[str] = set()
    for p in paths:
        try:
            raw = blobs.get(tree[p])
            doc = parse_json(raw.decode("utf-8")) if raw is not None else None
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(doc, Mapping) and isinstance(rs := doc.get("rows"), list):
            out.update(
                r["id"] for r in rs if isinstance(r, Mapping) and isinstance(r.get("id"), str)
            )
    return out


__all__ = ["DirectiveValidationError", "validate_memory_block_directives"]
