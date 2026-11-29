"""Building one memory side's derived index in its own bounded child process, and reading two back.

**Why a process.** The two cold sides of a never-opened review are two independent index builds, but
each build is CPU-bound Python (parse, validate, write). Two threads of one interpreter overlap in
wall time yet take longer than the pair built one after the other: the GIL serializes them and the
interleaving costs about a fifth on top. Two processes run on two cores, so the pair finishes in
about the longer build — the wall the requirement asks for — while the request keeps its one
interpreter for everything else.

**At most one child per side.** :func:`build_side_pair` spawns exactly one child for each side it is
given, never more, and stops every one of them before it answers.

**What the child answers.** One JSON line naming the operation and the tree it built: the index's
state, problems and database path; or that side's own typed failure (a tree Git cannot produce, a
cache it cannot write) with the error text; or an unexpected failure. The parent builds the wire
model from that answer, so the reply's wording stays in
:mod:`agents_remember.application.review_side_open`. A child that exits without a well-formed answer
for its own tree is that side's process failure, and the pair re-raises the first such failure in
side order.

**A child is never left behind.** The launcher gives it its own session and process group, the read's
cancellation token is polled while the pair runs (the D569 stop), and the ``finally`` stops anything
still running. :mod:`agents_remember.kernel.side_build_process` also ends the group when the
dashboard dies. A stopped build leaves only a temporary file behind, which the cache's eviction
prunes once its builder is gone; a published index is renamed into place whole.

**Identity.** The child refuses to build for a dashboard it does not share: it verifies the package
root, its own interpreter and the loaded source digest, so an index is never served from a build
other than the one this process reports (INV-AYMK61).

**The master.** A child is told which master its side serves, exactly as the parent's own cache is,
so a cold-built index carries the same working-set attribution as a warm reuse (LRL-R04).
"""

from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final, Literal

import agents_remember
from agents_remember.kernel.read_cancellation import raise_if_read_cancelled
from agents_remember.kernel.side_build_process import (
    PARENT_PID_ENV,
    arm_side_build_child,
    stop_side_build_group,
)
from agents_remember.memory.knowledge_index import KnowledgeIndexCache, MasterClaim, MemoryTreeError
from agents_remember.serving.build_info import process_serving_build, runtime_source_digest

__all__ = ["CHILD_MODULE", "SideBuildError", "SideOutcome", "build_side_pair", "main"]

OPERATION: Final = "review-side-build/v1"
CHILD_MODULE: Final = "agents_remember.application.review_side_build"
EXIT_BUILD_MISMATCH: Final = 75
# The master state the parent states on the child's command line; anything but the terminal word
# is read as active, so an unfamiliar spelling can never retire a live master's files.
_MASTER_ACTIVE: Final = "active"
_MASTER_TERMINAL: Final = "terminal"
# The parent looks at its children's pipes this often; the read's token is checked on every turn.
_POLL_SECONDS: Final = 0.05
_MAX_DETAIL_CHARS: Final = 400

OutcomeKind = Literal["built", "unavailable", "failed"]


class SideBuildError(RuntimeError):
    """A side build did not answer: no complete, identified index exists for that side."""


@dataclass(frozen=True)
class SideOutcome:
    """One side's child answer: its index, that side's own failure, or an unexpected one.

    ``started_at``/``finished_at`` are the parent's monotonic readings of the child's spawn and its
    answer. They are the child build's published span (the request reports them to its open's stage
    table); an outcome assembled by hand carries none and reports no span.
    """

    kind: OutcomeKind
    state: Literal["complete", "partial"] | None = None
    problems: tuple[tuple[str, str], ...] = ()
    database: Path | None = None
    detail: str = ""
    started_at: float | None = None
    finished_at: float | None = None


def build_side_pair(
    cache_directory: Path,
    repository: Path,
    trees: Mapping[str, str],
    *,
    master: MasterClaim | None = None,
) -> dict[str, SideOutcome]:
    """Build one child per named side at once and answer each side's outcome.

    A read whose askers are all gone stops here: the token is checked before any child starts and
    on every poll turn, and the ``finally`` stops the group of every child still running, so an
    abandoned read leaves no builder behind.
    """

    raise_if_read_cancelled()
    children: dict[str, subprocess.Popen[bytes]] = {}
    started: dict[str, float] = {}
    outcomes: dict[str, SideOutcome] = {}
    try:
        # Spawn inside the guard: a side that cannot start still stops the child already running.
        for side, tree in trees.items():
            started[side] = time.monotonic()
            children[side] = _spawn(cache_directory, repository, tree, master)
        with selectors.DefaultSelector() as ready:
            for side, child in children.items():
                assert child.stdout is not None  # _spawn always pipes it
                ready.register(child.stdout, selectors.EVENT_READ, side)
            while len(outcomes) < len(children):
                for key, _events in ready.select(_POLL_SECONDS):
                    side = key.data
                    outcomes[side] = replace(
                        _outcome(children[side], trees[side]),
                        started_at=started[side],
                        finished_at=time.monotonic(),
                    )
                    ready.unregister(key.fileobj)
                raise_if_read_cancelled()
    finally:
        for side, child in children.items():
            if side not in outcomes:
                stop_side_build_group(child)
            for pipe in (child.stdout, child.stderr):
                if pipe is not None:
                    pipe.close()
    return outcomes


def main(arguments: list[str] | None = None) -> int:
    """The child's entry: build the one side it was given and answer it on one JSON line."""

    argv = sys.argv[1:] if arguments is None else arguments
    if len(argv) != 10:
        _say(
            {
                "operation": OPERATION,
                "ok": False,
                "kind": "failed",
                "detail": "ten arguments are required",
            }
        )
        return 2
    (
        cache_directory,
        repository,
        tree,
        package_root,
        python_executable,
        source_digest,
        master_repository,
        master_name,
        master_document,
        master_state,
    ) = argv
    master = (
        None
        if not master_name
        else MasterClaim(
            name=master_name,
            repository=master_repository,
            document=master_document or None,
            active=master_state != _MASTER_TERMINAL,
        )
    )
    arm_side_build_child()
    mismatch = _identity_mismatch(package_root, python_executable, source_digest)
    if mismatch is not None:
        _say(
            {
                "operation": OPERATION,
                "ok": False,
                "kind": "mismatch",
                "tree": tree,
                "detail": mismatch,
            }
        )
        return EXIT_BUILD_MISMATCH
    try:
        with KnowledgeIndexCache(Path(cache_directory), master=master).for_git_tree(
            Path(repository), tree
        ) as index:
            answer = {
                "operation": OPERATION,
                "ok": True,
                "tree": tree,
                "state": index.state.state,
                "problems": [list(problem) for problem in index.state.problems],
                "database": index.database_path.as_posix(),
            }
    except (MemoryTreeError, OSError, ValueError) as error:
        # This side's own answer, worded by the parent exactly as the in-process open words it.
        answer = {
            "operation": OPERATION,
            "ok": False,
            "kind": "unavailable",
            "tree": tree,
            "detail": str(error),
        }
    except Exception as error:
        answer = {
            "operation": OPERATION,
            "ok": False,
            "kind": "failed",
            "tree": tree,
            "detail": f"{type(error).__name__}: {error}",
        }
    _say(answer)
    return 0


def _say(answer: object) -> None:
    print(json.dumps(answer), flush=True)


def _identity_mismatch(package_root: str, python_executable: str, source_digest: str) -> str | None:
    root = Path(agents_remember.__file__).resolve().parent
    if root.as_posix() != package_root:
        return f"the side build child imported {root} instead of {package_root}"
    if Path(sys.executable).resolve().as_posix() != python_executable:
        return f"the side build child runs {sys.executable} instead of {python_executable}"
    if runtime_source_digest(Path(package_root)) != source_digest:
        return (
            "the side build child imported a different build than the dashboard booted with; "
            "restart the dashboard so it serves the build that is installed now"
        )
    return None


def _spawn(
    cache_directory: Path, repository: Path, tree: str, master: MasterClaim | None
) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(
            _child_command(cache_directory, repository, tree, master),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=_import_root().parent.as_posix(),
            env=_environment(),
            start_new_session=True,
        )
    except OSError as error:
        raise SideBuildError(f"the side build child could not start: {error}") from error


def _child_command(
    cache_directory: Path, repository: Path, tree: str, master: MasterClaim | None
) -> list[str]:
    digest = process_serving_build().source_digest
    if digest is None:
        raise SideBuildError(
            "this process has no loaded source digest, so no child could build an index it shares"
        )
    return [
        sys.executable,
        "-P",  # the current directory never shadows the package this child must import
        "-m",
        CHILD_MODULE,
        cache_directory.as_posix(),
        repository.as_posix(),
        tree,
        _import_root().as_posix(),
        Path(sys.executable).resolve().as_posix(),
        digest,
        "" if master is None else master.repository,
        "" if master is None else master.name,
        "" if master is None or master.document is None else master.document,
        _MASTER_ACTIVE if master is None or master.active else _MASTER_TERMINAL,
    ]


def _import_root() -> Path:
    return Path(agents_remember.__file__).resolve().parent


def _environment() -> dict[str, str]:
    # One exact import root, also for source-only launches; never guess an installed alternative.
    return {
        **os.environ,
        "PYTHONPATH": _import_root().parent.as_posix(),
        PARENT_PID_ENV: str(os.getpid()),
    }


def _outcome(child: subprocess.Popen[bytes], tree: str) -> SideOutcome:
    assert child.stdout is not None and child.stderr is not None  # _spawn always pipes them
    line = child.stdout.readline()
    child.wait()
    errors = child.stderr.read().decode("utf-8", "replace")
    try:
        answer = json.loads(line)
    except ValueError:
        return SideOutcome(kind="failed", detail=_process_detail(child, errors))
    if (
        not isinstance(answer, dict)
        or answer.get("operation") != OPERATION
        or answer.get("tree") != tree
    ):
        return SideOutcome(kind="failed", detail=_process_detail(child, errors))
    if answer.get("ok") is True:
        return _built(answer)
    kind = answer.get("kind")
    detail = str(answer.get("detail") or "")
    if kind == "unavailable":
        return SideOutcome(kind="unavailable", detail=detail)
    return SideOutcome(kind="failed", detail=detail or _process_detail(child, errors))


def _built(answer: Mapping[str, object]) -> SideOutcome:
    state = answer.get("state")
    database = answer.get("database")
    problems = answer.get("problems")
    if state not in ("complete", "partial") or not isinstance(database, str) or not database:
        return SideOutcome(kind="failed", detail="the side build child answered a malformed index")
    if not isinstance(problems, list):
        return SideOutcome(kind="failed", detail="the side build child answered a malformed index")
    parsed: list[tuple[str, str]] = []
    for problem in problems:
        if (
            not isinstance(problem, list)
            or len(problem) != 2
            or not all(isinstance(part, str) for part in problem)
        ):
            return SideOutcome(
                kind="failed", detail="the side build child answered a malformed index"
            )
        parsed.append((problem[0], problem[1]))
    return SideOutcome(kind="built", state=state, problems=tuple(parsed), database=Path(database))


def _process_detail(child: subprocess.Popen[bytes], errors: str) -> str:
    tail = next(
        (line for line in reversed(errors.strip().splitlines()) if line.strip()), "no stderr"
    )
    return (
        f"the side build child exited with code {child.returncode} without an index: "
        f"{tail[-_MAX_DETAIL_CHARS:]}"
    )


if __name__ == "__main__":  # pragma: no cover - the child entry point itself
    raise SystemExit(main())
