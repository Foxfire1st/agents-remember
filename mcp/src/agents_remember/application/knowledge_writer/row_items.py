"""Read newly authored history items without dropping or normalizing tokens."""

from __future__ import annotations

from typing import Any

RowItemIssue = tuple[str, str, str | None, str | None]


def read_row_items(value: Any) -> tuple[tuple[str, ...], tuple[RowItemIssue, ...]]:
    """Return verbatim tokens and structured (message, field, expected, observed) refusals."""
    if value is None:
        return (), ()
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list):
        msg = f"'items' is a list of worklist item IDs, not {value!r}"
        return (), ((msg, "items", "list[str]", type(value).__name__),)
    items: list[str] = []
    refusals: list[RowItemIssue] = []
    for item in values:
        if not isinstance(item, str):
            msg = f"invalid item {item!r}: a worklist item ID is text"
            refusals.append((msg, "items", "str", type(item).__name__))
        else:
            items.append(item)
            if not item.strip():
                msg = (
                    f"invalid item {item!r}: a worklist item ID is not blank; "
                    "name the worklist's item ID instead"
                )
                refusals.append((msg, "items", "str", "str"))
    return tuple(items), tuple(refusals)
