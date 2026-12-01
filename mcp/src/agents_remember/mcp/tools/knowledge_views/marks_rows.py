"""The rows one marks view (weakness or dependent) holds, before the answer's bound applies."""

from __future__ import annotations

from typing import Any

from agents_remember.application.knowledge_read_defaults import effective_compact
from agents_remember.application.knowledge_reader.marks import (
    DependentRead,
    compact_dependent_rows,
    dependent_list,
    weakness_list,
)

from .read_request import ReadToolRequest


def marks_rows(request: ReadToolRequest, selection: Any) -> list[dict[str, Any]]:
    """The rows one marks view holds, before the answer's bound is applied.

    The dependent view answers compact rows by default (``effective_compact``): the compact
    projection omits the moved-link commit walk, which the explicit full shape keeps.
    """

    folder = request.folder or request.source_path
    if request.view == "weakness":
        return weakness_list(
            selection,
            folder=folder,
            kind=request.weakness_kind,
            include_closed=request.include_closed,
        )
    compact = effective_compact(request.view, request.compact)
    rows = dependent_list(
        selection,
        folder=folder,
        stale_only=request.stale_only,
        stands_on=request.stands_on,
        read=DependentRead(include_moving_commit=not compact),
    )
    return compact_dependent_rows(rows) if compact else rows


__all__ = ["marks_rows"]
