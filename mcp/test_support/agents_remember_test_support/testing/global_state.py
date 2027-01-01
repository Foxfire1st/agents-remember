"""The closed register and test isolation owners of product process-wide state."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from types import ModuleType
from typing import Any, Literal

from agents_remember.kernel.primitives import checkout_coordination

from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS, wait_until

type _ProcessStateTreatment = Literal["restored", "reset", "constant for tests", "quiescent"]


@dataclass(frozen=True)
class OwnedMutableState:
    name: str
    snapshot: Any
    restore: Any


@dataclass(frozen=True)
class ProcessMutableState:
    module: str
    attribute: str
    treatment: _ProcessStateTreatment
    reason: str
    reset: Callable[[ModuleType, str], None] | None = None

    @property
    def name(self) -> str:
        return f"{self.module}.{self.attribute}"


@dataclass
class _PytestProcessState:
    snapshot: dict[str, Any] | None = None


#: Generous join bound for a watchdog thread between test modules; it exits on its own stop flag.
BUILD_WATCHDOG_JOIN_SECONDS = 30.0


def _reset_build_watchdog(module: ModuleType, attribute: str) -> None:
    """Stop a preceding module's build watchdog thread before forgetting the reference."""

    thread = getattr(module, attribute, None)
    if thread is None:
        return
    # A loaded owner may stand in a placeholder here rather than a thread; only a live thread can be
    # joined, and the row's contract is that the reference is cleared either way.
    if isinstance(thread, threading.Thread) and thread.is_alive():
        thread.join(BUILD_WATCHDOG_JOIN_SECONDS)
    setattr(module, attribute, None)


def _clear(module: ModuleType, attribute: str) -> None:
    getattr(module, attribute).clear()


def _clear_cache(module: ModuleType, attribute: str) -> None:
    getattr(module, attribute).cache_clear()


def _stop_spawned(module: ModuleType, attribute: str) -> None:
    processes = getattr(module, attribute)
    for process in tuple(processes):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=HANG_GUARD_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=HANG_GUARD_SECONDS)
    processes.clear()


def _finish_quality_runs(module: ModuleType, attribute: str) -> None:
    def finished() -> bool:
        with module._lock:
            return all(run.status != "running" for run in getattr(module, attribute).values())

    wait_until(finished, "memory-quality module workers completed before reset")
    with module._lock:
        getattr(module, attribute).clear()


def _reset_sweep_cursor(module: ModuleType, attribute: str) -> None:
    del attribute
    module._reset_sweep_cursor()


def _reset_tool_writer(module: ModuleType, attribute: str) -> None:
    del attribute
    module.reset_tool_writer()


def _reset_background_pool(module: ModuleType, attribute: str) -> None:
    del attribute
    with module._BACKGROUND_POOL_LOCK:
        executor = module._BackgroundPool.executor
        if executor is not None:
            executor.shutdown(wait=True)
            module._BackgroundPool.executor = None


def _reset_process_worktree_watch(module: ModuleType, attribute: str) -> None:
    held = getattr(module, attribute)
    for watch in list(held.values()):
        shutdown = getattr(watch, "shutdown", None)
        if callable(shutdown):
            shutdown()  # its reader thread and inotify instance end with the module
    held.clear()


def _reap_handed_over(module: ModuleType, attribute: str) -> None:
    """Forget each handed-over child that is reaped now or is no child of this process any more.

    ``waitpid`` with ``WNOHANG`` reaps a child whose end has come, and an id that is no child of
    this process (``ChildProcessError``) has nothing left to reap: both leave the set. A child that
    answers 0 is still this process's own and unreaped: it stays in the set, owned by the module's
    deferred reap (its sweep on the end of a child). Nothing is waited for, nothing is signalled.
    """

    held = getattr(module, attribute)
    for child in tuple(held):
        try:
            ended = os.waitpid(child, os.WNOHANG)[0]
        except ChildProcessError:
            ended = child
        if ended:
            held.discard(child)


def _declare_default_serving_way(module: ModuleType, attribute: str) -> None:
    """Declare the default serving way again, a full server on its own streams."""

    setattr(module, attribute, module.ServingWay())


def _row(
    module: str,
    attribute: str,
    reason: str,
    reset: Callable[[ModuleType, str], None] | None = _clear,
    *,
    treatment: _ProcessStateTreatment = "reset",
) -> ProcessMutableState:
    return ProcessMutableState(f"agents_remember.{module}", attribute, treatment, reason, reset)


# A reset never imports its product module. Tables whose tests deliberately register a
# temporary row are restored per test; import-only tables must survive deferred imports.
# Quiescent owners release their entries when their test-owned operations finish.
# Every discovered state has exactly one row; test_suite_load_independence checks both ways.
PROCESS_MUTABLE_STATES = (
    _row(
        "application.curation_pipeline.backends.token_gate",
        "_encoding",
        "Forget the cached vendored tiktoken encoding between test modules.",
        _clear_cache,
    ),
    _row(
        "application.knowledge_gate.predicates",
        "GATE_PREDICATES",
        "Written only by the module's import-time predicate registrations.",
        None,
        treatment="constant for tests",
    ),
    _row(
        "application.knowledge_reader.timeline",
        "_converted_range",
        "Forget converted-history memoization between test modules.",
        _clear_cache,
    ),
    _row(
        "application.knowledge_worklist.registry",
        "ITEM_KINDS",
        "Tests register temporary item kinds and must restore the imported table.",
        None,
        treatment="restored",
    ),
    _row(
        "application.master_architect_record",
        "_HOST_PORTS",
        "Forget host adapters bound by a preceding module's explainer-control test.",
    ),
    _row(
        "application.memory_quality.runs",
        "_registry",
        "Complete the module's owned workers before forgetting retained quality runs.",
        _finish_quality_runs,
    ),
    _row(
        "application.review_memo_store",
        "_STORES",
        "Forget which memo stores a preceding module's process opened, restored and saved.",
    ),
    _row(
        "application.review_memo_store",
        "_git_identity",
        "Forget the Git version a preceding module's memo store namespace was read from.",
        _clear_cache,
    ),
    _row(
        "application.review_memo_store",
        "_grammar_identity",
        "Forget the grammar bytes a preceding module's memo store namespace was read from.",
        _clear_cache,
    ),
    _row(
        "application.review_prewarm",
        "_PREWARM",
        "Forget the landed-base prewarm worker a preceding module's landing request made; the "
        "module's own reset closes its thread and child, so the row only drops the reference.",
    ),
    _row(
        "application.role_capsules.wire_budget",
        "_wire_encoding",
        "Forget the cached vendored tiktoken encoding between test modules.",
        _clear_cache,
    ),
    _row(
        "application.settings.locks",
        "_IN_PROCESS_LOCKS",
        "Forget per-path settings write mutexes after the test module's contenders have ended.",
    ),
    _row(
        "application.task_projection.statuses",
        "UNREACHABLE_STATUSES",
        "The empty status vocabulary is written only at import and tests only read it.",
        None,
        treatment="constant for tests",
    ),
    _row(
        "application.tool_answer_log",
        "_FOLDER_BUDGETS",
        "Forget per-folder measured answer budgets between test modules.",
    ),
    _row(
        "canvas.explainer_service",
        "_IN_FLIGHT_SENDS",
        "Forget a preceding module's in-flight send ledgers between test modules.",
    ),
    _row(
        "canvas.explainer_service",
        "_BUILD_STATES",
        "Forget a preceding module's in-flight build ledgers between test modules.",
    ),
    # A build in flight owns cancel events and may own a watchdog thread; clearing them under a live
    # build leaves its turn with nothing to cancel against, so these are restored around each test
    # rather than wiped between modules.
    _row(
        "canvas.explainer_service",
        "_BUILD_CANCELS",
        "Forget a preceding module's build cancel events between test modules.",
    ),
    _row(
        "canvas.explainer_service",
        "_BUILD_WATCHDOG",
        "Stop a preceding module's build watchdog thread between test modules.",
        _reset_build_watchdog,
    ),
    _row(
        "canvas.kit_references",
        "_js_language",
        "Forget loaded JavaScript grammar memoization between test modules.",
        _clear_cache,
    ),
    _row(
        "cli.pipeline.delivery_intents",
        "_IN_FLIGHT_INTENTS",
        "Forget in-flight pipeline delivery intent slots between test modules.",
    ),
    _row(
        "cli.role_held_messages",
        "_sweep_walks",
        "Close suspended sweep walks before forgetting them between test modules.",
        _reset_sweep_cursor,
    ),
    _row(
        "cli.role_message_files",
        "_NEXT_COUNTER",
        "Forget message-stem counters between test modules.",
    ),
    _row(
        "kernel.atomic_write",
        "_temps_in_flight",
        "Forget this process's in-flight temp paths between test modules.",
    ),
    _row(
        "kernel.recorded_reads",
        "_HELD",
        "Forget the file identities held against their stats between test modules.",
    ),
    _row(
        "kernel.file_lock",
        "_thread_mutexes",
        "Forget per-path mutexes after the test module's contenders have ended.",
    ),
    _row(
        "kernel.file_lock",
        "_verified_lock_paths",
        "Every test module must establish its own filesystem exclusion capability.",
    ),
    _row(
        "kernel.primitives.checkout_coordination",
        "_declared",
        "The execution-mode declaration is restored and a leaking test is named.",
        None,
        treatment="restored",
    ),
    _row(
        "kernel.primitives.runtime_config",
        "_LEGACY_GATE_DELEGATION_WARNED",
        "Every test module must observe its own legacy delegation warning.",
    ),
    _row(
        "kernel.read_cancellation",
        "PAGE_READS",
        "Forget held page opens and active page-read counts between test modules.",
    ),
    _row(
        "mcp.seat.children",
        "_handed_over",
        "Forget handed-over children reaped or no longer ours; a pending one stays with its sweep.",
        _reap_handed_over,
    ),
    _row(
        "mcp.serving_way",
        "_declared",
        "A module that declared a seat server or fallback must not set another's serving way.",
        _declare_default_serving_way,
    ),
    _row(
        "memory.conversion.base",
        "_cache",
        "Forget comparison bases so every module establishes its own conversion inputs.",
    ),
    _row(
        "memory.knowledge_index.cache",
        "_builds",
        "The builder releases its destination and settles its future on success or failure.",
        None,
        treatment="quiescent",
    ),
    _row(
        "memory.knowledge_index.cache",
        "_active_temps",
        "The builder releases its temporary path in its cleanup before returning or raising.",
        None,
        treatment="quiescent",
    ),
    _row(
        "models.host.port",
        "_SUPPLIER",
        "Forget the agent host a preceding module's composition bound; the bootstrap binds again.",
    ),
    _row(
        "models.host.port",
        "_BOUND",
        "Forget the agent host a preceding module resolved; the next use resolves the new binding.",
    ),
    _row(
        "memory.knowledge_index.parse_cache",
        "_RESOLVED_CLASSES",
        "Forget the record classes a preceding module's pickle payloads resolved.",
    ),
    _row(
        "memory_quality.knowledge_validator.registry",
        "_REGISTRY",
        "Tests register temporary validation rules and must restore the imported table.",
        None,
        treatment="restored",
    ),
    _row(
        "memory_quality.style.citations.grammars",
        "_process_typescript_anchor_identifier",
        "Forget process-owned TypeScript anchor memoization between test modules.",
        _clear_cache,
    ),
    _row(
        "memory_quality.style.citations.highlights_service",
        "_VERIFIED_BUNDLES",
        "Forget smoke-compiled highlight bundle verdicts between test modules.",
    ),
    _row(
        "memory_quality.style.citations.highlights_service",
        "_COMPILED_BUNDLES",
        "Forget compiled tree-sitter highlight query bundles between test modules.",
    ),
    _row(
        "memory_quality.style.citations.highlights_service",
        "_HIGHLIGHT_CACHE",
        "Forget cached UTF-16 syntax highlight payloads between test modules.",
    ),
    _row(
        "memory_quality.style.citations.highlights_service",
        "_HIGHLIGHT_CACHE_STATS",
        "Forget highlight cache accounting counters between test modules.",
    ),
    _row(
        "memory_quality.style.citations.language_cache",
        "_CUSTOM_DLL_HANDLES",
        "Forget cached custom shared-library handles between test modules.",
    ),
    _row(
        "memory_quality.style.citations.language_cache",
        "_LOADED_LANGUAGES",
        "Forget loaded cached grammar instances between test modules.",
    ),
    _row(
        "memory_quality.style.citations.language_cache",
        "_select_platform_wheel_cached",
        "Forget memoized platform wheel selection between test modules.",
        _clear_cache,
    ),
    _row(
        "memory_quality.style.citations.language_cache",
        "_supported_platform_tags",
        "Forget memoized supported platform tags between test modules.",
        _clear_cache,
    ),
    _row(
        "memory_quality.style.citations.language_catalog",
        "load_language_catalog",
        "Forget memoized language catalog lock between test modules.",
        _clear_cache,
    ),
    _row(
        "memory_quality.style.citations.language_scanner",
        "_REPO_LANGUAGE_SETS",
        "Forget cached repository language sets between test modules.",
    ),
    _row(
        "memory_quality.style.citations.tags_engine",
        "compile_query",
        "Forget compiled tree-sitter query memoization between test modules.",
        _clear_cache,
    ),
    _row(
        "observer.tool_events",
        "_ToolEventRegistry.instance",
        "Clear the installed tool-event writer between test modules.",
        _reset_tool_writer,
    ),
    _row(
        "serving.background_accounting",
        "_BackgroundPool.executor",
        "Drain and shut down the module's background threads before forgetting the pool.",
        _reset_background_pool,
    ),
    _row(
        "serving.build_info",
        "process_serving_build",
        "Recompute serving identity so another module cannot inherit a patched build resolver.",
        _clear_cache,
    ),
    _row(
        "serving.changeset_cache",
        "_OBJECT_HISTORY",
        "Forget the process's object-store census history between test modules.",
    ),
    _row(
        "serving.explainer_move_watch",
        "_WATCHES",
        "Forget per-root move watches between test modules.",
    ),
    _row(
        "serving.daemon",
        "_spawned",
        "Terminate and reap only children tracked as spawned by this process.",
        _stop_spawned,
    ),
    _row(
        "serving.files",
        "_repo_catalog_cache",
        "Forget repository catalog TTL results between test modules.",
    ),
    _row(
        "serving.projections.host_activity",
        "_ENDINGS",
        "Forget retained host-publication endings between test modules.",
    ),
    _row(
        "serving.projections.host_activity",
        "_ROLE_RECORDS",
        "Forget retained host role records between test modules.",
    ),
    _row(
        "serving.projections.projection_store",
        "_last_task_payload_warn",
        "A preceding module cannot suppress a task-payload warning.",
    ),
    _row(
        "serving.projections.snapshots_impl._closeout_queue",
        "_digest_file_stats",
        "Forget retained task-tree file identities between test modules.",
    ),
    _row(
        "serving.projections.snapshots_impl._closeout_queue",
        "_held_door_sources",
        "Forget each sprint's held door sources and the stats they were read under.",
    ),
    _row(
        "serving.leaf_worktree_watch",
        "_PROCESS_WATCH",
        "Shut the process's one worktree watch down between test modules.",
        _reset_process_worktree_watch,
    ),
    _row(
        "serving.review_open_observation",
        "OPEN_OBSERVATIONS",
        "Forget open observations, page streams, and the bound opened callback between test modules.",
    ),
    _row(
        "tasks.document_field_effects",
        "_validated_roots",
        "Forget the task-document schema roots already validated between test modules.",
    ),
    _row(
        "worktrees.modules.kept_capture",
        "_HELD",
        "Forget held worktree capture witnesses between test modules.",
    ),
    _row(
        "worktrees.integration.lifecycle.lifecycle_location_cache",
        "_location_cache",
        "Forget retained lifecycle locations between test modules.",
    ),
    _row(
        "worktrees.integration.lifecycle.lifecycle_operation_record_cache",
        "_process_operation_records",
        "Forget process-owned stat-bound lifecycle operation records between test modules.",
    ),
    _row(
        "serving.projections.projection_store",
        "_repo_surface_cache",
        "Forget repository-surface TTL results between test modules.",
    ),
    _row(
        "serving.projections.snapshots_impl._common",
        "_status_payload_cache",
        "Forget status TTL results between test modules.",
    ),
    _row(
        "worktrees.integration.atomic_series_terminal",
        "_THREAD_ACTIVE",
        "Forget terminal permits after the module's publications have completed.",
    ),
)


def reset_process_mutable_state() -> None:
    """Reset only already-imported owners at each module boundary."""
    for state in PROCESS_MUTABLE_STATES:
        module = sys.modules.get(state.module)
        if module is not None and state.reset is not None:
            state.reset(module, state.attribute)


def _mapping_snapshot(module: str, attribute: str) -> dict[str, Any]:
    return dict(getattr(sys.modules[module], attribute))


def _mapping_restore(module: str, attribute: str, snapshot: dict[str, Any]) -> None:
    mapping = getattr(sys.modules[module], attribute)
    mapping.clear()
    mapping.update(snapshot)


OWNED_MUTABLE_STATES = tuple(
    OwnedMutableState(
        name=state.name,
        snapshot=lambda state=state: _mapping_snapshot(state.module, state.attribute),
        restore=lambda previous, state=state: _mapping_restore(
            state.module, state.attribute, previous
        ),
    )
    for state in PROCESS_MUTABLE_STATES
    if state.treatment == "restored"
)
_PYTEST_PROCESS_STATE = _PytestProcessState()


def snapshot_owned_mutable_state() -> dict[str, Any]:
    return {
        state.name: state.snapshot()
        for state in OWNED_MUTABLE_STATES
        if state.name.rpartition(".")[0] in sys.modules
    }


def restore_owned_mutable_state(previous: dict[str, Any]) -> list[str]:
    """Restore every loaded owned global, returning the complete list that changed."""
    changed: list[str] = []
    for state in OWNED_MUTABLE_STATES:
        if state.name not in previous:
            continue
        after = state.snapshot()
        state.restore(previous[state.name])
        if after != previous[state.name]:
            changed.append(f"{state.name}: before={previous[state.name]!r}, after={after!r}")
    return changed


def begin_pytest_process() -> None:
    """Declare the process before production collection imports, once per session."""
    if _PYTEST_PROCESS_STATE.snapshot is None:
        _PYTEST_PROCESS_STATE.snapshot = snapshot_owned_mutable_state()
    checkout_coordination.declare_test_process()


def end_pytest_process() -> None:
    """Restore the execution-mode registry after every pytest exit path."""
    if _PYTEST_PROCESS_STATE.snapshot is not None:
        restore_owned_mutable_state(_PYTEST_PROCESS_STATE.snapshot)
        _PYTEST_PROCESS_STATE.snapshot = None


@contextmanager
def preserve_owned_mutable_state() -> Iterator[None]:
    """Contain a production entry point whose contract is to set process state."""
    previous = snapshot_owned_mutable_state()
    try:
        yield
    finally:
        restore_owned_mutable_state(previous)
