"""The refusals a stale MCP build gives: before a publication runs, and when a module will not load."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agents_remember.application.tool_build_currentness import current_tool_build_currentness
from agents_remember.models.build_currentness import BuildCurrentnessPayload
from agents_remember.serving import build_currentness as currentness
from agents_remember.serving import build_info

from .serving_way import SEAT_SERVER, declared_serving_way, registry_role

_WRITERS = frozenset(
    {
        "worktree_closeout_apply",
        "worktree_integrate",
        "worktree_checkpoint_landing",
        "worktree_record_landing",
        "direct_landing",
        "worktree_sync",
        "lifecycle_finalize_task",
        "citation_note_revision",
        "route_index_refresh",
        "memory_init",
        "memory_baseline_adopt",
        "memory_carryover_apply",
        "task_reopen",
    }
)


def is_stale_build_write(name: str, arguments: Mapping[str, Any]) -> bool:
    """Match publication, not every side effect; reads and previews remain usable.

    L84-R2 prevents old loaded gates from publishing after an installed cutover.
    This does not police checkout work, unknown
    build identities, host operations, messages or newly introduced tool names.
    """
    if arguments.get("dry_run") is True:
        return False
    if name in _WRITERS or (name == "knowledge_write" and arguments.get("commit") is True):
        return True
    if name == "citation_fix":
        return arguments.get("mode", "sync") != "poll"
    if name == "curator_coherence":
        request = arguments.get("request")
        return isinstance(request, Mapping) and request.get("action") == "publish"
    if name == "task_doc":
        # The authoring owner is loaded only for this operation, never during discovery.
        from agents_remember.application.task_docs.task_doc_tools import (  # noqa: PLC0415
            VALID_OPERATIONS,
        )

        operation = arguments.get("operation")
        return operation in VALID_OPERATIONS and operation != "linkage_report"
    return False


def _onto_the_installed_build() -> str:
    """What brings this process onto the installed build, by the way it serves."""
    # A seat's server is shared by the seat's threads and is not restarted by anyone: the thread
    # that connects again is served by the installed build.
    if declared_serving_way().way == SEAT_SERVER:
        return "Reconnect the tool server in this thread, or reload the seat"
    return "Restart or reconnect this MCP server"


def stale_build_refusal(name: str, reading: BuildCurrentnessPayload) -> dict[str, Any]:
    """Report both builds and the user-owned server restart, before a writer runs."""
    from agents_remember.application.tool_response import complete_tool_response  # noqa: PLC0415

    return complete_tool_response(
        name,
        {
            "ok": False,
            "code": "server-build-stale",
            "error": (
                f"This MCP server loaded build {reading.loadedDigest}; the installed build is "
                f"{reading.installedDigest}. {_onto_the_installed_build()} before "
                "publishing changes, or restart the dashboard if it serves this call."
            ),
            "buildCurrentness": reading.model_dump(mode="json", exclude_none=True),
        },
    )


def _import_failure_cause(error: BaseException | None) -> str:
    """The named import failure, formatted to close its sentence when one is given."""
    return f": {type(error).__name__}: {error}" if error is not None else ""


def _import_refusal_advice(no_side_effects: bool) -> str:
    """What the caller may conclude and do, which differs once a mutating handler entered."""
    if no_side_effects:
        return (
            " Nothing was published or changed."
            f" {_onto_the_installed_build()} to serve the installed build, and call the tool again."
        )
    return (
        " The call had already started before the module load failed, so partial side effects"
        " may have occurred. Verify and reconcile the tool's state before retrying."
        f" {_onto_the_installed_build()} first, so the retry is served by the installed build."
    )


def stale_build_import_refusal(
    name: str,
    reading: BuildCurrentnessPayload,
    error: BaseException | None = None,
    *,
    no_side_effects: bool = False,
) -> dict[str, Any]:
    """Answer a module that would not load against files that changed after the build loaded.

    ``no_side_effects`` says whether the call can have changed anything before the module load
    failed. The pre-dispatch publication check, a lazy builder lookup miss, and a read-only or
    otherwise non-writing call leave nothing behind. A mutating handler that had already started
    may have. The fail-safe default is the warning: only the proven case claims that nothing was
    published or changed and tells the caller to call the tool again.
    """
    from agents_remember.application.tool_response import complete_tool_response  # noqa: PLC0415

    return complete_tool_response(
        name,
        {
            "ok": False,
            "code": "server-build-stale",
            "error": (
                f"This MCP server loaded build {reading.loadedDigest}; the installed build is "
                f"{reading.installedDigest}. Loading the tool's Python module failed because the "
                f"source files changed on disk after this process loaded its build"
                f"{_import_failure_cause(error)}."
                f"{_import_refusal_advice(no_side_effects)}"
            ),
            "buildCurrentness": reading.model_dump(mode="json", exclude_none=True),
        },
    )


def stale_build_import_refusal_if_stale(
    name: str, error: BaseException, *, no_side_effects: bool = False
) -> dict[str, Any] | None:
    """The import refusal when the files now differ from the loaded build, else ``None``.

    A dispatch reading that is already stale-installed is reused. Every other case compares the
    files freshly, so an editable checkout (whose ordinary calls carry no reading) and a reading
    cached as current before the change are both decided on what is on disk now.
    """
    reading = current_tool_build_currentness()
    if reading is None:
        reading = currentness.inspect_build(
            build_info.process_serving_build(), role=registry_role(), refresh=True
        )
    if reading.state != "stale":
        return None
    return stale_build_import_refusal(name, reading, error, no_side_effects=no_side_effects)
