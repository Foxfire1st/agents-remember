"""One Intent review open's stage table: where its wall went, kept in memory (LRL-R03).

A cold review open is one opaque wait: the probes say which stage costs the seconds, but the open
itself publishes no breakdown, so a reader cannot tell a cold index build from a slow catalogue or
from two builds running one after the other. This module is that breakdown and nothing else: the
first read of an open makes its table, each boundary the open crosses appends one row with its start
offset and its duration, and each memory side's index build reports its own span.

**Observation only.** A mark with no open in reach is a no-op, so every application path that reports
here keeps its reply, its decisions and its failures byte for byte. Nothing in this module builds,
reads a tree, or decides a cache state: it records what its callers already did, and the values it
reports (``hit``, ``miss``, ``partial``, ``unavailable``) are the cache's own answers.

**Bounded by construction (D2/D4).** The process keeps at most :data:`STAGE_CAPACITY` tables, the
oldest evicted; one table keeps at most :data:`MAX_STAGE_ROWS` rows, the excess counted in
``dropped``; and nothing is ever written to disk. The registry is a working surface for a reader
looking at the page now, never the record of what an open cost -- the server log line published when
the table closes is.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

__all__ = [
    "MAX_STAGE_ROWS",
    "STAGE_CAPACITY",
    "STAGE_STATES",
    "OpenStages",
    "ReviewStageRegistry",
    "SideReport",
    "mark_stage",
    "note_side",
    "note_trees",
    "stage_read",
    "stage_span",
    "stages_recorded_for",
]

logger = logging.getLogger(__name__)

#: The most opens whose tables a process keeps; the oldest is evicted beyond this. A page opens one
#: review at a time, so this covers the session's recent past rather than a history.
STAGE_CAPACITY: Final = 16
#: One table's own bound: an open's six reads append a handful of rows each. A client that keeps
#: reading under one id cannot grow the table past this; the excess is counted, never kept.
MAX_STAGE_ROWS: Final = 256
#: The per-side cache states this table reports; the value is the cache's own answer, not a guess.
STAGE_STATES: Final = ("hit", "miss", "partial", "unavailable")
#: The review reads whose opens record a stage table. The table's own read is excluded: a read of
#: the table would otherwise list itself among the recent opens.
_REVIEW_PATH_PREFIX: Final = "/api/review/"
_STAGE_READS_THEMSELVES: Final = ("/api/review/intent/stages",)


def stages_recorded_for(path: str) -> bool:
    """Whether a request on ``path`` belongs to an open whose stage table is kept."""

    return path.startswith(_REVIEW_PATH_PREFIX) and not path.startswith(_STAGE_READS_THEMSELVES)


@dataclass(frozen=True)
class SideReport:
    """One memory side as a request observed it: its cache state and its build span, if any.

    It is one typed value rather than a list of loose arguments because the fields are one fact --
    "how this side was had, and what it cost" -- and because ``build_started``/``build_finished``
    are the parent's monotonic readings of a child's spawn and answer, never a duration alone.
    """

    side: str
    cache: str
    state: str
    tree: str | None = None
    build_started: float | None = None
    build_finished: float | None = None


@dataclass
class _Side:
    """One memory side as the open first observed it, with its child build's span when it had one."""

    side: str
    cache: str
    state: str
    tree: str | None = None
    build_start_seconds: float | None = None
    build_seconds: float | None = None

    def as_json(self) -> dict[str, object]:
        body: dict[str, object] = {"side": self.side, "cache": self.cache, "state": self.state}
        if self.tree is not None:
            body["tree"] = self.tree
        if self.build_start_seconds is not None and self.build_seconds is not None:
            body["buildStartSeconds"] = round(self.build_start_seconds, 3)
            body["buildSeconds"] = round(self.build_seconds, 3)
        return body


@dataclass
class _Row:
    """One stage of one read: its start offset from the table's start and its duration."""

    stage: str
    read: str
    offset_seconds: float
    seconds: float
    detail: str | None = None
    side: str | None = None
    cache: str | None = None
    state: str | None = None
    build_start_seconds: float | None = None
    build_seconds: float | None = None

    def as_json(self) -> dict[str, object]:
        body: dict[str, object] = {
            "stage": self.stage,
            "read": self.read,
            "offsetSeconds": round(self.offset_seconds, 3),
            "seconds": round(self.seconds, 3),
        }
        for name in ("detail", "side", "cache", "state"):
            value = getattr(self, name)
            if value is not None:
                body[name] = value
        if self.build_start_seconds is not None and self.build_seconds is not None:
            body["buildStartSeconds"] = round(self.build_start_seconds, 3)
            body["buildSeconds"] = round(self.build_seconds, 3)
        return body


@dataclass
class OpenStages:
    """One open's rows, reads, side states and tree ids, written by its reads as they pass.

    Every mutation takes the table's lock, because an open's six reads run concurrently on worker
    threads. The first side observation of each side is the one the summary reports -- a later read
    that finds the index warm records its own ``side`` row but cannot overwrite the build that made
    it -- and the total is the last recorded boundary, not a clock read that keeps growing after the
    open ended.
    """

    key: str
    open_id: str | None
    repository: str | None = None
    master: str | None = None
    leaf: str | None = None
    started: float = field(default_factory=time.monotonic)
    started_at: str = field(
        default_factory=lambda: datetime.now(UTC).isoformat(timespec="milliseconds")
    )
    _rows: list[_Row] = field(default_factory=list)
    _reads: list[str] = field(default_factory=list)
    _sides: dict[str, _Side] = field(default_factory=dict)
    _trees: dict[str, str] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _last_mark: float = 0.0
    _closed: bool = False
    _total: float | None = None
    dropped: int = 0

    # -- writers ------------------------------------------------------------------------------

    def mark(self, stage: str, read: str, *, detail: str | None = None) -> None:
        """Append one boundary of one read, at the moment it happened."""

        with self._lock:
            if self._closed:
                return
            offset = time.monotonic() - self.started
            self._keep_read(read)
            self._append(
                _Row(stage=stage, read=read, offset_seconds=offset, seconds=0.0, detail=detail)
            )
            self._last_mark = max(self._last_mark, offset)

    def span(self, stage: str, read: str, begin: float, *, detail: str | None = None) -> None:
        """Append one stage that ran from ``begin`` to now, with both its offset and its duration."""

        with self._lock:
            if self._closed:
                return
            end = time.monotonic()
            self._keep_read(read)
            self._append(
                _Row(
                    stage=stage,
                    read=read,
                    offset_seconds=begin - self.started,
                    seconds=end - begin,
                    detail=detail,
                )
            )
            self._last_mark = max(self._last_mark, end - self.started)

    def note_side(self, report: SideReport, *, read: str) -> None:
        """Record one side's cache state, and its child build's span when one ran.

        ``report.build_started``/``build_finished`` are the parent's monotonic readings of the
        child's spawn and its answer. A side opened in this process (a warm hit, a predeclared
        side, an in-process build) reports a hit with no readings and its own measured span for a
        build, so a warm side can never be reported as one.
        """

        with self._lock:
            if self._closed:
                return
            span_start = (
                None if report.build_started is None else report.build_started - self.started
            )
            span_seconds = (
                None
                if report.build_started is None or report.build_finished is None
                else report.build_finished - report.build_started
            )
            self._keep_read(read)
            self._sides.setdefault(
                report.side,
                _Side(
                    side=report.side,
                    cache=report.cache,
                    state=report.state,
                    tree=report.tree,
                    build_start_seconds=span_start,
                    build_seconds=span_seconds,
                ),
            )
            offset = time.monotonic() - self.started if span_start is None else span_start
            self._append(
                _Row(
                    stage="side",
                    read=read,
                    offset_seconds=offset,
                    seconds=0.0 if span_seconds is None else span_seconds,
                    side=report.side,
                    cache=report.cache,
                    state=report.state,
                    build_start_seconds=span_start,
                    build_seconds=span_seconds,
                )
            )
            self._last_mark = max(self._last_mark, offset + (span_seconds or 0.0))

    def note_trees(self, **trees: str | None) -> None:
        """Record the comparison's code and memory tree ids, once the resolution knows them."""

        with self._lock:
            if self._closed:
                return
            for name, tree in trees.items():
                if tree is not None:
                    self._trees[name] = tree

    def close(self) -> None:
        """Freeze the total and publish the one structured log line; idempotent."""

        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._total = self._last_mark
            body = self._json_locked()
        logger.info("review open stages: %s", _dumps(body))

    # -- readers ------------------------------------------------------------------------------

    def as_json(self) -> dict[str, Any]:
        """The table as one JSON-safe body; a live table's total runs to its last boundary."""

        with self._lock:
            return self._json_locked()

    # -- internals ----------------------------------------------------------------------------

    def _keep_read(self, read: str) -> None:
        if read not in self._reads:
            self._reads.append(read)

    def _append(self, row: _Row) -> None:
        if len(self._rows) >= MAX_STAGE_ROWS:
            self.dropped += 1
            return
        self._rows.append(row)

    def _json_locked(self) -> dict[str, Any]:
        total = max(self._last_mark, 0.0) if self._total is None else self._total
        body: dict[str, object] = {
            "open": self.open_id,
            "repository": self.repository,
            "master": self.master,
            "leaf": self.leaf,
            "startedAt": self.started_at,
            "closed": self._closed,
            "totalSeconds": round(total, 3),
            "reads": list(self._reads),
            "trees": dict(self._trees),
            "sides": [self._sides[side].as_json() for side in self._sides],
            "buildOverlap": _overlap(self._sides),
            "stages": [row.as_json() for row in self._rows],
        }
        if self.dropped:
            body["dropped"] = self.dropped
        return body


def _overlap(sides: dict[str, _Side]) -> bool | None:
    """Whether the two sides' build spans overlap; ``None`` when fewer than two spans exist.

    ``None`` is the honest answer for a warm or half-cached open: there is no pair of spans to
    compare, and a ``false`` would read as "built one after the other".
    """

    spans = [
        (side.build_start_seconds, side.build_start_seconds + side.build_seconds)
        for side in sides.values()
        if side.build_start_seconds is not None and side.build_seconds is not None
    ]
    if len(spans) < 2:
        return None
    latest_start = max(start for start, _end in spans)
    earliest_end = min(end for _start, end in spans)
    return latest_start < earliest_end


class ReviewStageRegistry:
    """The process's recent opens' tables, bounded by :data:`STAGE_CAPACITY`, oldest evicted."""

    def __init__(self, capacity: int = STAGE_CAPACITY) -> None:
        self.capacity = capacity
        self._tables: OrderedDict[str, OpenStages] = OrderedDict()
        self._lock = threading.Lock()
        self._reads = 0
        self.evicted = 0

    def begin(self, open_id: str | None, *, leaf: tuple[str, str, str] | None = None) -> OpenStages:
        """Make this open's table (replacing a closed one under the same id) and keep it.

        A read that names no open id still records its own table honestly: it is keyed under a
        per-read name, carries ``open: null``, and is closed when that read ends.
        """

        with self._lock:
            if open_id is None:
                self._reads += 1
                key = f"read-{self._reads}"
            else:
                key = open_id
            replaced = self._tables.pop(key, None)
            table = OpenStages(
                key=key,
                open_id=open_id,
                repository=None if leaf is None else leaf[0],
                master=None if leaf is None else leaf[1],
                leaf=None if leaf is None else leaf[2],
            )
            self._tables[key] = table
            self._tables.move_to_end(key)
            while len(self._tables) > self.capacity:
                _evicted_key, evicted = self._tables.popitem(last=False)
                self.evicted += 1
                evicted.close()
        if replaced is not None:
            replaced.close()
        return table

    def get(self, open_id: str) -> OpenStages | None:
        """The table kept under ``open_id``, or ``None`` when it is not among the recent opens."""

        with self._lock:
            return self._tables.get(open_id)

    def recent(self) -> list[OpenStages]:
        """Every kept table, newest first."""

        with self._lock:
            return list(reversed(self._tables.values()))

    def held(self) -> int:
        with self._lock:
            return len(self._tables)

    def clear(self) -> None:
        """Forget every kept table (the process's own reset; nothing is logged for it)."""

        with self._lock:
            self._tables.clear()
            self._reads = 0
            self.evicted = 0


def _dumps(body: dict[str, object]) -> str:
    return json.dumps(body, sort_keys=True)


# -- the read in flight ------------------------------------------------------------------------

#: The table of the review read running in this context, and the path it arrived on. Both are set
#: by :func:`stage_read` from the middleware, which is the one place that knows the open id and the
#: path; a read outside a review path has none, and every helper below then does nothing.
_read_table: ContextVar[OpenStages | None] = ContextVar("review_open_stage_table", default=None)
_read_path: ContextVar[str] = ContextVar("review_open_stage_path", default="")


@contextmanager
def stage_read(table: OpenStages, path: str, *, close_after: bool) -> Iterator[None]:
    """Bind ``table`` to this read: its request boundary now, its send boundary when it ends."""

    table.mark("request", path)
    token_table = _read_table.set(table)
    token_path = _read_path.set(path)
    ended = False
    try:
        yield
        ended = True
    finally:
        # A read that raised never sent a response; its table says so rather than claiming one.
        table.mark("sent" if ended else "ended", path)
        _read_path.reset(token_path)
        _read_table.reset(token_table)
        if close_after:
            table.close()


def mark_stage(stage: str, *, detail: str | None = None) -> None:
    """Record one boundary of the review read in this context (a no-op outside one)."""

    table = _read_table.get()
    if table is not None:
        table.mark(stage, _read_path.get(), detail=detail)


@contextmanager
def stage_span(stage: str, *, detail: str | None = None) -> Iterator[None]:
    """Time one stage of the review read in this context (a no-op outside one)."""

    table = _read_table.get()
    if table is None:
        yield
        return
    begin = time.monotonic()
    try:
        yield
    finally:
        table.span(stage, _read_path.get(), begin, detail=detail)


def note_side(report: SideReport) -> None:
    """Report one memory side's cache state and span to the open in this context."""

    table = _read_table.get()
    if table is not None:
        table.note_side(report, read=_read_path.get())


def note_trees(**trees: str | None) -> None:
    """Report the comparison's tree ids to the open in this context."""

    table = _read_table.get()
    if table is not None:
        table.note_trees(**trees)
