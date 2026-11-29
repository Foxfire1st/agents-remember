"""Which masters a cached knowledge index serves, recorded in a small bounded sidecar.

The cache's working-set budget is counted per master: the indexes of one master's leaves are one
working set, and a tree two masters read is one file that serves both. The index file itself is
built from one memory tree and knows no task, so every hit and every build records the master it
served beside the index -- ``<index>.masters`` -- and only when that claim is new.

A master is identified by its repository and name (``<repo>/<master>``): the cache directory is
per coordination root, and two repositories may use one sprint name. The sidecar also carries the
path of the master's own task document, so any process -- the dashboard or a cold build child --
can re-derive the master's current state (:func:`current`) instead of trusting the bit recorded at
the last touch.

The sidecar is a hint, exactly as the zero-byte ``.used`` recency marker is: a missing, unreadable
or refused marker costs at most an eviction preference or a rebuild, never a read. Its list is
bounded, so a file shared by more masters than :data:`MAX_ATTRIBUTED_MASTERS` forgets its stalest
claims instead of growing without bound. A claim's ``active`` is the state its writer knew; a pass
or report re-derives it from the document, and a document that cannot be read keeps the master
active.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from agents_remember.tasks.readiness import master_is_terminal
from agents_remember.tasks.store import read_task_doc

__all__ = [
    "MARKER_SUFFIX",
    "MAX_ATTRIBUTED_MASTERS",
    "MasterClaim",
    "attribution_path",
    "current",
    "forget",
    "read",
    "record",
]

# A shared index is read by the leaves of one or two masters; the bound keeps the sidecar small
# enough to rewrite on a hit while a stale claim beyond it can only cost an eviction preference.
MAX_ATTRIBUTED_MASTERS: Final = 16
MARKER_SUFFIX: Final = ".masters"
_SCHEMA: Final = "ar-index-masters/v1"


@dataclass(frozen=True)
class MasterClaim:
    """One master an index serves: its repository and name, its document, and its last-known state.

    ``document`` is the master's own ``task.json`` when the caller knows it; a claim without one
    cannot be re-derived, so its recorded ``active`` is all the cache has, and a claim whose
    document cannot be read stays active (reclaiming a live master's files is the failure this
    state must not cause).
    """

    name: str
    repository: str = ""
    document: str | None = None
    active: bool = True

    @property
    def identity(self) -> str:
        """The master's qualified name: its repository and its sprint name, never the bare name."""

        return f"{self.repository}/{self.name}" if self.repository else self.name


def attribution_path(index: Path) -> Path:
    """The sidecar of one index file: beside the index, never inside it."""

    return index.with_name(f"{index.name}{MARKER_SUFFIX}")


def read(index: Path) -> tuple[MasterClaim, ...]:
    """The masters recorded for ``index``, oldest first; an unreadable marker records none."""

    try:
        document = json.loads(attribution_path(index).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    return _claims(document)


def record(index: Path, claim: MasterClaim) -> None:
    """Record that ``claim``'s master uses ``index``; an unchanged claim writes nothing.

    The most recent :data:`MAX_ATTRIBUTED_MASTERS` claims are kept, so a file shared by more masters
    forgets its stalest ones. Two processes claiming one file at once can each merge what they read
    before the other wrote; a lost claim costs an eviction preference, never a wrong read.
    """

    if not claim.name:
        return
    current = read(index)
    if any(one == claim for one in current):
        return
    kept = [one for one in current if one.identity != claim.identity]
    kept.append(claim)
    _write(attribution_path(index), tuple(kept[-MAX_ATTRIBUTED_MASTERS:]))


def current(claim: MasterClaim) -> MasterClaim:
    """``claim`` re-derived from its master document now; an unreadable or absent one stays active."""

    if not claim.document:
        return claim
    try:
        document = read_task_doc(Path(claim.document))
    except (OSError, ValueError):
        return replace(claim, active=True)
    return replace(claim, active=not master_is_terminal(document))


def forget(index: Path) -> None:
    """Remove the sidecar with its index; deletion is best effort, like every marker here."""

    with contextlib.suppress(OSError):
        attribution_path(index).unlink()


def _claims(document: object) -> tuple[MasterClaim, ...]:
    if not isinstance(document, dict) or document.get("schema") != _SCHEMA:
        return ()
    entries = document.get("masters")
    if not isinstance(entries, list):
        return ()
    claims: list[MasterClaim] = []
    for entry in entries[:MAX_ATTRIBUTED_MASTERS]:
        if not isinstance(entry, dict):
            continue
        name, active = entry.get("name"), entry.get("active")
        repository, document_path = entry.get("repository"), entry.get("document")
        if not isinstance(name, str) or not name or not isinstance(active, bool):
            continue
        claims.append(
            MasterClaim(
                name=name,
                repository=repository if isinstance(repository, str) else "",
                document=document_path
                if isinstance(document_path, str) and document_path
                else None,
                active=active,
            )
        )
    return tuple(claims)


def _write(marker: Path, claims: tuple[MasterClaim, ...]) -> None:
    """Write the sidecar in place, best effort, under the same link guard as the usage marker.

    A torn write is read back as no attribution and the next claim replaces it, which costs an
    eviction preference at most. The open never truncates before the link check, so a link planted
    at the marker's name can never be used to rewrite its target.
    """

    payload = json.dumps(
        {
            "schema": _SCHEMA,
            "masters": [
                {
                    "repository": one.repository,
                    "name": one.name,
                    "document": one.document,
                    "active": one.active,
                }
                for one in claims
            ],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    try:
        descriptor = os.open(
            marker,
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            0o600,
        )
    except OSError:
        return
    try:
        current = os.fstat(descriptor)
        if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
            return
        os.ftruncate(descriptor, 0)
        os.write(descriptor, payload)
    except OSError:
        return
    finally:
        os.close(descriptor)
