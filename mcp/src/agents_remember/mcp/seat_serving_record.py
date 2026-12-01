"""The file that says afterwards when a seat was not served the ordinary way.

One line per forwarder that fell back to a full server of its own, and per thread that reached a
server again after it had lost one, in ``<coordination root>/logs/seat-serving.jsonl``. The file is
for a person who asks later why a seat ran several servers or why a call failed.

Every write keeps the newest ``KEPT_LINES`` lines and drops the rest, so the file is bounded by
its writers and needs no other owner. Serving never depends on it: a line that cannot be written
is dropped.
"""

from __future__ import annotations

import json
import os
import time
from contextlib import suppress
from pathlib import Path

from agents_remember.errors import LockCapabilityError
from agents_remember.kernel.atomic_write import atomic_write_text
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.core import ServingWayName
from agents_remember.observer.events import now_iso
from agents_remember.serving.build_info import process_serving_build

from .serving_way import REASON_CHARACTERS

FILE_NAME = "seat-serving.jsonl"
KEPT_LINES = 500
# Writers are servers of several seats; each holds the lock for one small rewrite.
_LOCK_SECONDS = 2.0


def seat_serving_file(config: McpRuntimeConfig) -> Path:
    """The one file of a coordination root. Not a tool log: it lies beside their folder."""

    return config.coordination_root / "logs" / FILE_NAME


def _kept_lines(path: Path) -> list[str]:
    try:
        return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, UnicodeError):
        return []


def record_seat_serving(
    config: McpRuntimeConfig, *, seat: str | None, way: ServingWayName, reason: str
) -> None:
    """Add one line for this process; never raises."""

    line = json.dumps(
        {
            "at": now_iso(),
            "seat": seat,
            "pid": os.getpid(),
            "way": way,
            "build": process_serving_build().source_digest,
            "reason": " ".join(reason.split())[:REASON_CHARACTERS],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    path = seat_serving_file(config)
    with (
        suppress(OSError, LockCapabilityError),
        exclusive_file_lock(path, "seat serving file", deadline=time.monotonic() + _LOCK_SECONDS),
    ):
        kept = [*_kept_lines(path), line][-KEPT_LINES:]
        atomic_write_text(path, "\n".join(kept) + "\n")
