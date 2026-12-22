"""The writer's mechanical carry-forward of ``carried`` entries (MIK-R08 definition 4, MIK-R12).

An entry is ``carried`` when its path's blob at C differs from the entry's ``blob`` while the range
its locator names at C holds identical content: the file changed elsewhere, the anchored bytes did
not. Such an entry needs no disposition; the writer re-records it at C in every operation:

* ``blob`` becomes the path's blob at C;
* a ``line_range`` takes the lines its range maps to through the zero-context diff (a symbol keeps its
  name, and a ``file`` anchor with identical content already has the same blob).

Nothing else changes: not the locator kind, not the name, not ``content``. An entry whose content at
C differs, or whose locator does not resolve there, is never touched -- that is the curator's item.

A row of the owner's open history file that covers a carried entry with the entry's old anchor as its
``after`` gets the new anchor as its ``after`` in the same operation, because MIK-R07 rule 4 binds
``after`` to the entry's anchor in K_C and a mechanical ``blob`` update never reopens an item
(MIK-R07, Failure). A closed history file is frozen and is never edited.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agents_remember.application.knowledge_worklist.code import CodeReadError, CodeTrees
from agents_remember.application.knowledge_writer.code_anchors import CodeSnapshot
from agents_remember.application.knowledge_writer.memory_state import MemoryState, Owner
from agents_remember.memory.conversion.code_objects import CodeObjects

__all__ = ["CarryResult", "carry_entries", "mapped_anchor"]


@dataclass(frozen=True, slots=True)
class CarryResult:
    """Exact carried sidecar entry IDs and open history subjects updated by carry-forward."""

    entry_ids: tuple[str, ...] = ()
    history_subjects: tuple[str, ...] = ()


def mapped_anchor(
    code: CodeTrees, source: str, anchor: dict[str, Any], blob: str | None
) -> dict[str, Any] | None:
    """``anchor`` re-recorded at ``blob``: a ``line_range`` mapped through the zero-context diff.

    The new anchor records ``blob`` and the content its range holds there; ``None`` when the
    locator does not resolve (a range with no image, a symbol not bound once, a file gone).
    MIK-R14's ``still_rejected`` refresh re-anchors a link target through the same mapping.
    """

    if blob is None:
        return None
    locator = anchor.get("locator") or {}
    try:
        resolved = code.resolve(source, locator, str(anchor.get("blob")), blob)
    except CodeReadError:
        return None
    if resolved is None:
        return None
    moved = dict(locator)
    if moved.get("kind") == "line_range":
        moved["start"], moved["end"] = resolved.span
    return {**anchor, "locator": moved, "blob": blob, "content": resolved.content}


def _carried_anchor(code: CodeTrees, source: str, anchor: dict[str, Any], blob: str) -> Any:
    mapped = mapped_anchor(code, source, anchor, blob)
    if mapped is None or mapped["content"] != anchor.get("content"):
        return None
    return mapped


def carry_entries(state: MemoryState, snapshot: CodeSnapshot, owner: Owner) -> CarryResult:
    """Re-record every carried entry of the candidate at C; return exact carried IDs & subjects."""

    code = CodeTrees(CodeObjects(snapshot.root), snapshot.tree, snapshot.tree)
    moved: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for path, sidecar in list(state.sidecars()):
        source = str(sidecar.get("path"))
        blob = snapshot.blobs.get(source)
        if blob is None:
            continue
        for key in ("realizes", "proves"):
            for entry in sidecar.get(key) or ():
                anchor = entry.get("anchor")
                if not isinstance(anchor, dict) or anchor.get("blob") == blob:
                    continue
                carried = _carried_anchor(code, source, anchor, blob)
                if carried is None:
                    continue
                entry["anchor"] = carried
                state.touch(path)
                moved[str(entry.get("id"))] = (
                    {**anchor, "path": source},
                    {**carried, "path": source},
                )
    carried_subjects = _carry_rows(state, owner, moved)
    return CarryResult(entry_ids=tuple(sorted(moved)), history_subjects=carried_subjects)


def _carry_rows(
    state: MemoryState, owner: Owner, moved: dict[str, tuple[dict[str, Any], dict[str, Any]]]
) -> tuple[str, ...]:
    path, _attempt = state.history_target(owner)
    history = state.document(path)
    if not moved or history is None or history.get("closed") is True:
        return ()
    updated_subjects: set[str] = set()
    for row in history.get("rows") or ():
        for cover in row.get("covers") or ():
            carried = moved.get(str(cover.get("id")))
            if carried is not None and cover.get("after") == carried[0]:
                cover["after"] = carried[1]
                state.touch(path)
                if isinstance(subject := row.get("subject"), str) and subject.strip():
                    updated_subjects.add(subject.strip())
    return tuple(sorted(updated_subjects))
