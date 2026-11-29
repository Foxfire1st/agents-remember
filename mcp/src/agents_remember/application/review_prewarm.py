"""Prewarming the next leaf's base index at a landing, out of band (LRL-R05).

A leaf's first Intent review open needs an index for its base memory tree as well as for its
candidate tree. At a landing the master's memory tip has just moved to the landed tree, so that tip
is the base of the master's next leaf: known, stable and not under a waiting page. The landing asks
for that single entry to be built ahead of time; the next first open then reuses it -- a base hit,
with only its candidate side building.

**Out of band by construction.** :meth:`LandedBasePrewarm.request` records the newest request and
returns: the build runs in one bounded child process behind one daemon thread, so the landing's own
duration and outcome never depend on it. Nothing here writes a review record, a reply, a comparison
or the landing protocol; a skipped or failed prewarm leaves the next open building exactly as it
does today.

**One per landing, bounded.** One pending request is kept: a later landing supersedes a request the
worker has not started yet, because only the master's newest tip can be the next leaf's base. One
worker thread and one child per request, and no queue grows. The cache itself refuses to publish a
speculative entry outside its budget's free room, so a prewarm never evicts another entry.

**What is reported.** One structured log line states ran / skipped+reason / failed+reason, the base
tree, the master, the bytes and the duration. The published entry carries the master's attribution,
so the cache's own report counts it under that master. Nothing is written to the review payload.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final, Literal, cast

import agents_remember
from agents_remember.application.review_master_claim import master_claim
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.memory.knowledge_index import (
    KnowledgeIndexCache,
    MasterClaim,
    MemoryTreeError,
    default_cache_directory,
)
from agents_remember.memory.knowledge_index.attribution import current
from agents_remember.serving.build_info import process_serving_build, runtime_source_digest
from agents_remember.worktrees.knowledge_gate import parent_memory_tip
from agents_remember.worktrees.worktree_contract import WorktreeContract

__all__ = [
    "CHILD_MODULE",
    "LandedBasePrewarm",
    "PrewarmAnswer",
    "PrewarmRequest",
    "landed_base_prewarm",
    "landed_base_request",
    "main",
    "request_landed_base_prewarm",
    "reset_landed_base_prewarm",
    "run_prewarm",
]

logger = logging.getLogger(__name__)

OPERATION: Final = "review-base-prewarm/v1"
CHILD_MODULE: Final = "agents_remember.application.review_prewarm"
EXIT_BUILD_MISMATCH: Final = 75
_MAX_DETAIL_CHARS: Final = 400
_STATES: Final = frozenset({"ran", "skipped", "failed"})


@dataclass(frozen=True)
class PrewarmRequest:
    """One landed base to warm: the coordination root, the repository and commit, and its master."""

    coordination_root: Path
    memory_repository: Path
    memory_commit: str
    master: MasterClaim
    leaf_id: str

    @property
    def cache_directory(self) -> Path:
        return default_cache_directory(self.coordination_root)

    def same_base(self, other: PrewarmRequest) -> bool:
        """Whether two requests warm one entry: the same repository land the same commit."""

        return (self.memory_repository, self.memory_commit) == (
            other.memory_repository,
            other.memory_commit,
        )


@dataclass(frozen=True)
class PrewarmAnswer:
    """One prewarm's outcome: it ran, it skipped for a reason, or it failed with the reason."""

    state: Literal["ran", "skipped", "failed"]
    reason: str | None
    tree: str | None
    bytes: int
    seconds: float
    detail: str | None = None

    def payload(self) -> dict[str, object]:
        return {
            "operation": OPERATION,
            "ok": self.state != "failed",
            "state": self.state,
            "reason": self.reason,
            "tree": self.tree,
            "bytes": self.bytes,
            "seconds": self.seconds,
            "detail": self.detail,
        }


def landed_base_request(
    config: McpRuntimeConfig, contract: WorktreeContract
) -> PrewarmRequest | None:
    """The next leaf's base after ``contract`` landed, or ``None`` when there is none to warm.

    Only a leaf's external memory has a next leaf's base: a master's own landing ends its line,
    a source-mode contract carries no memory repository, and a contract without a landed memory
    commit names no tree. Those cases are no request at all -- there is nothing to report against.
    """

    if contract.kind != "leaf" or contract.memory_mode != "external":
        return None
    repository = contract.memory_repo_path
    commit = contract.memory_content_commit
    if repository is None or not commit:
        return None
    # The next leaf's base is the parent line's memory tip -- the tree the landing just moved. A
    # tip that cannot be read leaves the landed memory commit, and the prewarm then either builds
    # that tree or reports its failure; the next open builds as it always did either way.
    with contextlib.suppress(RuntimeError, OSError, ValueError):
        commit = parent_memory_tip(contract) or commit
    return PrewarmRequest(
        coordination_root=config.coordination_root,
        memory_repository=Path(repository),
        memory_commit=commit,
        master=master_claim(contract),
        leaf_id=contract.leaf_id or contract.task_name,
    )


def run_prewarm(request: PrewarmRequest) -> PrewarmAnswer:
    """Resolve the landed base, skip when the master has no next leaf, and build the entry."""

    started = time.monotonic()
    if not current(request.master).active:
        # The master's own document proves it has no next leaf to warm this tip for.
        return _skip("no-next-leaf", started)
    try:
        cache = KnowledgeIndexCache(request.cache_directory, master=request.master)
        outcome = cache.prewarm(request.memory_repository, request.memory_commit)
    except (MemoryTreeError, OSError, ValueError) as error:
        return _fail("cache-unavailable", started, str(error))
    return PrewarmAnswer(
        state=outcome.state,
        reason=outcome.reason,
        tree=outcome.key,
        bytes=outcome.bytes,
        seconds=outcome.seconds,
        detail=outcome.detail,
    )


class LandedBasePrewarm:
    """One process's at-most-one prewarm of the next leaf's base; it never blocks its caller.

    The request flips one pending slot and returns. The worker takes the slot and runs the build
    through ``run`` -- the one child process -- and writes the outcome's one structured line. A
    request that raises in the worker is its own ``failed`` answer, never the landing's failure.
    """

    def __init__(self, run: Callable[[PrewarmRequest], PrewarmAnswer] | None = None) -> None:
        self._run: Callable[[PrewarmRequest], PrewarmAnswer] = (
            run if run is not None else _run_child
        )
        self._lock = threading.Lock()
        self._pending: PrewarmRequest | None = None
        self._handled: PrewarmRequest | None = None
        self._thread: threading.Thread | None = None
        self._idle = threading.Event()
        self._idle.set()
        self.closed = False

    def request(self, request: PrewarmRequest | None) -> bool:
        """Keep the newest request and start the worker when it is idle; never waits."""

        if request is None:
            return False
        with self._lock:
            if self.closed:
                return False
            if self._handled is not None and self._handled.same_base(request):
                return False  # this landing's base was already warmed
            self._pending = request
            self._idle.clear()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._work, name="review-base-prewarm", daemon=True
                )
                self._thread.start()
        return True

    def wait(self, timeout: float | None = None) -> bool:
        """Wait for the worker to drain its slot (a test seam; the landing never calls it)."""

        return self._idle.wait(timeout)

    def close(self) -> None:
        """Stop taking requests; the worker drains the one it already holds."""

        with self._lock:
            self.closed = True

    def _work(self) -> None:
        while True:
            with self._lock:
                if self._pending is None:
                    self._thread = None
                    self._idle.set()
                    return
                request, self._pending = self._pending, None
            started = time.monotonic()
            try:
                answer = self._run(request)
            except Exception as error:  # A prewarm failure is an answer, never a landing failure.
                answer = _fail("worker-failed", started, f"{type(error).__name__}: {error}")
            with self._lock:
                self._handled = request
            _log_answer(answer, request)


def _skip(reason: str, started: float) -> PrewarmAnswer:
    return PrewarmAnswer("skipped", reason, None, 0, time.monotonic() - started)


def _fail(reason: str, started: float, detail: str) -> PrewarmAnswer:
    return PrewarmAnswer("failed", reason, None, 0, time.monotonic() - started, detail=detail)


def _log_answer(answer: PrewarmAnswer, request: PrewarmRequest) -> None:
    """The one structured line a prewarm writes: its outcome, base tree, cost and reason."""

    logger.info(
        "review base prewarm",
        extra={
            "state": answer.state,
            "reason": answer.reason,
            "baseTree": answer.tree,
            "master": request.master.identity,
            "leaf": request.leaf_id,
            "bytes": answer.bytes,
            "seconds": round(answer.seconds, 3),
            "detail": answer.detail,
        },
    )


# -- the child process ------------------------------------------------------------------------


def main(arguments: list[str] | None = None) -> int:
    """The child's entry: build the one base it was given and answer it on one JSON line."""

    argv = sys.argv[1:] if arguments is None else arguments
    if len(argv) != 10:
        _say(
            {
                "operation": OPERATION,
                "ok": False,
                "state": "failed",
                "reason": "bad-arguments",
                "detail": "ten arguments are required",
            }
        )
        return 2
    (
        coordination_root,
        memory_repository,
        memory_commit,
        master_name,
        master_repository,
        master_document,
        leaf_id,
        package_root,
        python_executable,
        source_digest,
    ) = argv
    mismatch = _identity_mismatch(package_root, python_executable, source_digest)
    if mismatch is not None:
        _say(
            {
                "operation": OPERATION,
                "ok": False,
                "state": "failed",
                "reason": "build-mismatch",
                "detail": mismatch,
            }
        )
        return EXIT_BUILD_MISMATCH
    request = PrewarmRequest(
        coordination_root=Path(coordination_root),
        memory_repository=Path(memory_repository),
        memory_commit=memory_commit,
        master=MasterClaim(
            name=master_name,
            repository=master_repository,
            document=master_document or None,
        ),
        leaf_id=leaf_id,
    )
    _say(run_prewarm(request).payload())
    return 0


def _run_child(request: PrewarmRequest) -> PrewarmAnswer:
    """Spawn the one child that builds the base and read back its one-line answer."""

    build = process_serving_build()
    if build.source_digest is None:
        return _skip("no-servable-build", time.monotonic())
    started = time.monotonic()
    child = _spawn(request, build.source_digest)
    assert child.stdout is not None and child.stderr is not None  # _spawn always pipes them
    line = child.stdout.readline()
    errors = child.stderr.read().decode("utf-8", "replace")
    child.wait()
    for pipe in (child.stdout, child.stderr):
        pipe.close()
    try:
        answer = json.loads(line)
    except ValueError:
        return _process_answer(child, errors, started)
    parsed = _parsed_answer(answer)
    if parsed is None:
        return _process_answer(child, errors, started)
    if parsed.seconds <= 0.0:
        # The child answered before it could time a build (its own refusals): its answer is
        # surfaced as given and the parent's elapsed time is the attempt's duration.
        return replace(parsed, seconds=time.monotonic() - started)
    return parsed


def _spawn(request: PrewarmRequest, source_digest: str) -> subprocess.Popen[bytes]:
    build = process_serving_build()
    assert build.package_root is not None and build.python_executable is not None
    return subprocess.Popen(
        [
            sys.executable,
            "-P",  # the current directory never shadows the package this child must import
            "-m",
            CHILD_MODULE,
            request.coordination_root.as_posix(),
            request.memory_repository.as_posix(),
            request.memory_commit,
            request.master.name,
            request.master.repository,
            "" if request.master.document is None else request.master.document,
            request.leaf_id,
            build.package_root,
            build.python_executable,
            source_digest,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        # The child keeps building if the landing process exits first: its own session and one
        # exact import root, so the entry it publishes is one every reader of this build reuses.
        start_new_session=True,
        env={
            **os.environ,
            "PYTHONPATH": Path(build.package_root).parent.as_posix(),
        },
    )


def _parsed_answer(answer: object) -> PrewarmAnswer | None:
    """The child's answer, with its early refusals' absent cost fields read as not-yet-measured."""

    if not isinstance(answer, dict) or answer.get("operation") != OPERATION:
        return None
    state = answer.get("state")
    reason = answer.get("reason")
    tree = answer.get("tree")
    size = answer.get("bytes")
    seconds = answer.get("seconds")
    detail = answer.get("detail")
    if (
        state not in _STATES
        or (reason is not None and not isinstance(reason, str))
        or (tree is not None and not isinstance(tree, str))
        or (size is not None and not isinstance(size, int))
        or (seconds is not None and not isinstance(seconds, (int, float)))
    ):
        return None
    return PrewarmAnswer(
        state=cast(Literal["ran", "skipped", "failed"], state),
        reason=reason,
        tree=tree,
        bytes=0 if size is None else size,
        seconds=0.0 if seconds is None else float(seconds),
        detail=detail if isinstance(detail, str) else None,
    )


def _process_answer(child: subprocess.Popen[bytes], errors: str, started: float) -> PrewarmAnswer:
    """The answer for a child that produced none: its exit, its last stderr line, our elapsed."""

    tail = next(
        (line for line in reversed(errors.strip().splitlines()) if line.strip()), "no stderr"
    )
    return PrewarmAnswer(
        state="failed",
        reason="child-failed",
        tree=None,
        bytes=0,
        seconds=max(time.monotonic() - started, 0.0),
        detail=(
            f"the base prewarm child exited with code {child.returncode} without an answer: "
            f"{tail[-_MAX_DETAIL_CHARS:]}"
        ),
    )


def _identity_mismatch(package_root: str, python_executable: str, source_digest: str) -> str | None:
    root = _import_root()
    if root.as_posix() != package_root:
        return f"the base prewarm child imported {root} instead of {package_root}"
    if Path(sys.executable).resolve().as_posix() != python_executable:
        return f"the base prewarm child runs {sys.executable} instead of {python_executable}"
    if runtime_source_digest(Path(package_root)) != source_digest:
        return (
            "the base prewarm child imported a different build than the landing booted with; "
            "the landing's own process decides which build may publish an index it will reuse"
        )
    return None


def _import_root() -> Path:
    return Path(agents_remember.__file__).resolve().parent


def _say(answer: object) -> None:
    print(json.dumps(answer), flush=True)


# -- the landing's request --------------------------------------------------------------------

_PREWARM: dict[str, LandedBasePrewarm] = {}
_PREWARM_GUARD = threading.Lock()


def landed_base_prewarm() -> LandedBasePrewarm:
    """The process's one prewarm worker, made on first use."""

    with _PREWARM_GUARD:
        return _PREWARM.setdefault("process", LandedBasePrewarm())


def reset_landed_base_prewarm() -> None:
    """Forget the process's worker (tests, between modules)."""

    with _PREWARM_GUARD:
        worker = _PREWARM.pop("process", None)
    if worker is not None:
        worker.close()


def request_landed_base_prewarm(config: McpRuntimeConfig, contract: WorktreeContract) -> bool:
    """Ask for the next leaf's base after a landing; never raises into the landing."""

    try:
        request = landed_base_request(config, contract)
        if request is None:
            return False
        return landed_base_prewarm().request(request)
    except Exception:  # The landing's own outcome never depends on this request.
        logger.warning("review base prewarm could not be requested", exc_info=True)
        return False


if __name__ == "__main__":  # pragma: no cover - the child entry point itself
    raise SystemExit(main())
