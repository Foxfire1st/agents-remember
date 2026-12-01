"""The outcome of one run of a stored launch call, and how that run creates or opens a seat."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True, slots=True)
class LaunchOutcome:
    """What one run of a stored launch call established.

    ``created``: the agent exists in the runtime; ``execution`` and ``applied`` say where and with
    what. ``refused``: the runtime answered and no agent exists under the minted id, or the one
    that exists never got its first message and cannot be opened again (``lost_agent_id``).
    ``no-answer``: nothing usable came back, so the agent may or may not exist.
    """

    kind: Literal["created", "refused", "no-answer"]
    code: str | None = None
    message: str | None = None
    execution: dict[str, str] | None = None
    applied: dict[str, Any] | None = None
    warning: str | None = None
    # False while the agent this launch replaces has not been archived in the runtime.
    predecessor_settled: bool = True
    # The agent of a refused launch that exists in the runtime and is still to be archived.
    lost_agent_id: str | None = None
    workspace_preparation: str | None = None
    binding_confirmation: dict[str, Any] | None = None
    effective_launch_call: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class LaunchExecutionPolicy:
    """How ``run_launch_call`` runs creation or held-seat opening with L51-R2 confirmation."""

    mode: Literal["create", "open-held"] = "create"
    on_retry_agent: Callable[[str], Any] | None = None
