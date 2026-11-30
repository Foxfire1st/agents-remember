"""The second-copy finding of one launch receipt.

The bound `agents-remember-task` server serves a role's tools once. A seat may also load the
user's older `agents-remember` registration when the launch record does not prove the host kept
it out. The finding follows what the launch handed the host, never the harness's name.
"""

from __future__ import annotations

from typing import Any

from agents_remember.application.agent_binding import exclusion_keeps_copy_out

SECOND_COPY_WARNING = (
    "This seat may also load the AR tool server registered in your harness configuration. "
    "That registration is not needed: every AR seat starts with its own scoped "
    "agents-remember-task server. Remove the registration."
)


def second_copy_loaded(receipt: dict[str, Any]) -> bool:
    """Whether the started agent carries the product's tools a second time.

    The answer follows what the launch handed the host: either the host's exclusion record, or
    its record that the session is given the request's servers alone. A receipt with neither
    record, or with an earlier build's record, reads as loaded. An agent given no task server
    carries no second copy.
    """

    replay = receipt.get("replayRequest")
    applied = replay.get("serverExclusion") if isinstance(replay, dict) else None
    if applied is None:
        # The receipt drops replayRequest after the launch; the record survives at its top.
        applied = receipt.get("serverExclusion")
    tool_server = receipt.get("toolServer")
    carries_task_server = not isinstance(tool_server, dict) or bool(tool_server.get("applied"))
    instruction = receipt.get("acpInstruction")
    # An ACP session is given the request's servers and nothing else, so the host's record of
    # that instruction keeps the harness's own registration out without an exclusion record.
    if isinstance(instruction, dict) and instruction.get("acp") is True:
        return False
    return carries_task_server and not exclusion_keeps_copy_out(applied)


def second_copy_warning(receipt: dict[str, Any]) -> str | None:
    """The warning a receipt carries when the seat may load the user's AR server too."""

    return SECOND_COPY_WARNING if second_copy_loaded(receipt) else None
