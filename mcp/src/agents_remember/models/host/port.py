"""The typed agent-host port: what roles, Canvas and serving ask of the host, and its binding.

Callers reach the agent host only through :class:`HostPort`. The composition roots (the command
line, the tool server and the dashboard) bind one adapter with :func:`bind_host_port`, and every
host operation reads its authority per use from the ``McpRuntimeConfig`` it is given, so a
settings edit applies on the next call exactly as before. Failures cross as
``errors.HostCallFailure`` and ``errors.HostRuntimeFailure`` with the codes of
``kernel.primitives.control_vocabulary``; no raw host reply crosses the port.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from agents_remember.errors import (
    HostCallFailure,
    HostPortUnbound,
    RolePreparationError,
    SeatRefusal,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.role_launch import LaunchExecutionPolicy, LaunchOutcome

#: The budget of one host status observation, for the host and for the dashboard's own read.
STATUS_TIMEOUT_SECONDS = 5.0
# The host's word for a live agent whose harness process is not running.
_CLOSED_LIFECYCLE = "closed"


@dataclass(frozen=True, slots=True)
class AgentReading:
    """One answer of the runtime about one agent.

    ``reachable`` is false when there is no usable answer; ``unreachable_reason`` then says why.
    ``lifecycle`` is the runtime's own status word; ``attention`` its own mark on the agent
    (``finished``, ``error``, ``permission``). ``last_turn`` is known only for an idle agent
    with an open session: ``none`` (no turn yet), ``replied`` (the turn ended with the agent's
    reply, ``final_text``) or ``unreplied`` (it ended without one, as a cancelled turn does).
    """

    reachable: bool = True
    unreachable_reason: str | None = None
    found: bool = True
    archived: bool = False
    lifecycle: str | None = None
    pending_permission: str | None = None
    turn_active: bool = False
    error: str | None = None
    attention: str | None = None
    last_turn: Literal["none", "replied", "unreplied"] | None = None
    final_text: str | None = None

    @property
    def session_closed(self) -> bool:
        return self.lifecycle == _CLOSED_LIFECYCLE

    @property
    def last_turn_failed(self) -> bool:
        """An agent that is not in the error state but whose last turn failed.

        The runtime says so with its error text, or, when that text is gone (it does not outlive
        a closed session), with its error mark on an agent whose last turn left no reply.
        """

        return self.error is not None or (
            self.lifecycle == "idle" and self.attention == "error" and self.last_turn == "unreplied"
        )


@dataclass(frozen=True, slots=True)
class HostStartIdentity:
    """The host process's OS birth tick, scoped to one operating-system boot."""

    pid: int
    process_start: str
    boot_id: str

    def record(self) -> dict[str, object]:
        return {"pid": self.pid, "processStart": self.process_start, "bootId": self.boot_id}

    @classmethod
    def from_record(cls, value: object) -> HostStartIdentity | None:
        if not isinstance(value, dict):
            return None
        pid, start, boot = value.get("pid"), value.get("processStart"), value.get("bootId")
        if (
            type(pid) is not int
            or pid <= 0
            or not isinstance(start, str)
            or not start.isdecimal()
            or int(start) <= 0
            or not isinstance(boot, str)
            or not boot.strip()
        ):
            return None
        return cls(pid, start, boot)


@dataclass(frozen=True, slots=True)
class LiveAgents:
    """The agents the runtime holds that are not archived, from one listing.

    ``reachable`` is false when there is no usable answer; ``unreachable_reason`` then says why.
    ``complete`` is true only when the runtime said that the listing ended. Otherwise (the
    bridge's bound was reached, or a page announced more agents without naming where) an agent
    that is absent from ``agent_ids`` is unknown, not gone. ``server_id`` names the daemon
    that answered, so the dashboard's server notices a start of the host (MIK-R145 rule 1).
    """

    reachable: bool = True
    unreachable_reason: str | None = None
    agent_ids: frozenset[str] = frozenset()
    complete: bool = True
    server_id: str = ""
    start_identity: HostStartIdentity | None = None
    start_detail: str | None = None


@dataclass(frozen=True, slots=True)
class ResumeOutcome:
    """What the runtime answered to a resume: the agent afterwards, and why it stayed closed."""

    reading: AgentReading
    resumed: bool
    refusal: str | None = None


@dataclass(frozen=True)
class HostFrameFacts:
    """What the runtime says for the frame: does its daemon answer, who is it, where is Projects.

    ``detail`` says why the daemon counts as unreachable, or why no Projects workspace is named.
    """

    reachable: bool
    server_id: str | None = None
    projects_workspace_id: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class HostObservation:
    state: str
    line: str
    facts: dict[str, Any]

    @property
    def ready(self) -> bool:
        return self.state in {"running", "not configured"}


@dataclass(frozen=True)
class UsageReadBatch:
    """The stamped ends and the ordered seat candidates for each due report."""

    stamped_agents: list[str]
    periodic_candidates: dict[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class HostRuntime:
    """The configured host as callers name it: its state folder and its listen address."""

    home: Path
    listen: str


@dataclass(frozen=True, slots=True)
class SeatRegistration:
    """What the host records about a role seat: its role, its task key and its report path."""

    role: str
    task: str
    report_path: str


@dataclass(frozen=True, slots=True)
class SeatArchiveReply:
    """The host's answer to archiving one seat; each caller keeps its own reading of it.

    ``found``, ``archived`` and ``already_archived`` are ``None`` when the answer did not say.
    ``text`` is the host's own reason, or the whole answer for display when it gave none.
    """

    agent_id: str | None
    found: bool | None
    archived: bool | None
    already_archived: bool | None
    reason: str | None
    text: str


@dataclass(frozen=True, slots=True)
class MessageImage:
    """One image that goes with a message: its base64 data and its MIME type."""

    data: str
    mime_type: str


@dataclass(frozen=True, slots=True)
class MessageTextAttachment:
    """One text the host renders after the message text and its images, under ``title``."""

    title: str | None
    text: str
    mime_type: str = "text/plain"


@dataclass(frozen=True, slots=True)
class MessageSend:
    """One message for one seat under a stable message id that a retry repeats.

    ``images`` and ``attachments`` go with the message only when not empty. ``after_resume`` says
    the caller has just reopened the seat's session and the seat has tool servers, so the host
    waits for them before it looks at the seat. ``turn_reported_by_host`` says the host's own
    activity record showed a running turn just before the send.
    """

    agent_id: str
    message_id: str
    text: str
    after_resume: bool = False
    turn_reported_by_host: bool = False
    images: tuple[MessageImage, ...] = ()
    attachments: tuple[MessageTextAttachment, ...] = ()


@dataclass(frozen=True, slots=True)
class MessageDelivery:
    """The host's answer to one send.

    ``readable`` is false when the host gave no usable answer: the call failed for another reason
    than a busy recipient, or its reply held no delivery. ``refused`` is then
    ``host-unreachable`` and ``detail`` says why, adding that the message may have been taken
    when the call timed out or lost its connection; ``failure`` is the failed call when there was
    one.

    Otherwise ``delivered`` says whether the host took the message. When it did, ``taken`` is
    ``started``, ``steered`` or ``replaced``, and ``turn_id`` is the turn that took it when known.
    When it did not, ``refused`` says why (``not-found``, ``archived``, ``closed`` or ``busy``)
    with ``detail``, and ``permission_pending`` and ``permission`` are set when a permission prompt
    is the reason.
    """

    readable: bool
    delivered: bool = False
    taken: str | None = None
    turn_id: str | None = None
    refused: str | None = None
    detail: str | None = None
    permission_pending: bool = False
    permission: str | None = None
    failure: HostCallFailure | None = None


@dataclass(frozen=True, slots=True)
class TurnQuery:
    """Wait on the turn that consumes one message, at most ``wait_ms`` on the host."""

    agent_id: str
    message_id: str
    turn_id: str | None
    steered: bool
    wait_ms: int


@dataclass(frozen=True, slots=True)
class TurnRead:
    """What the host observed of the consuming turn; ``state`` names which fields are set."""

    state: Literal["running", "undecided", "permission", "ended", "unavailable", "unreadable"]
    turn_id: str | None = None
    reason: str | None = None
    permission: str | None = None
    outcome: str | None = None
    text: str | None = None
    text_truncated: bool = False
    error: str | None = None
    later_turn: bool = False


@dataclass(frozen=True, slots=True)
class SeatView:
    """The host's browser address of one seat's chat, or why there is none."""

    address: str | None
    detail: str | None


@dataclass(frozen=True, slots=True)
class FrameEmbed:
    """Where a browser on one listed dashboard origin reaches the host's web UI.

    ``provision_command`` is the host's own display text for provisioning it; the route only
    shows it.
    """

    frame_base_url: str
    provision_command: str


@dataclass(frozen=True, slots=True)
class FrameRefusal:
    """Why no frame is offered to a dashboard origin, before the host is asked anything.

    ``reason`` is the frame route's public word; ``detail`` adds what the word does not say.
    """

    reason: Literal["unreachable", "not-configured", "origin-not-listed"]
    detail: str


@dataclass(frozen=True, slots=True)
class ToolServerSpec:
    """The AR task server one seat starts with, as AR's launch builder states it.

    ``env`` is the server's whole environment in the builder's order; ``preapproved_tools`` are
    granted beside the provider's own grant; ``source_root`` is the package directory of the
    build that starts the seat.
    """

    name: str
    command: str
    args: tuple[str, ...]
    env: Mapping[str, str]
    source_root: Path
    preapproved_tools: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LaunchSelection:
    """One settings role's resolved harness choices for a seat; a falsy choice is not sent.

    ``choices`` and ``extra_args`` are the selection's own records, which the seat's provenance
    stores as they are.
    """

    provider: str
    model: str | None = None
    effort: str | None = None
    mode: str | None = None
    feature_values: Mapping[str, object] = field(default_factory=dict)
    choices: Mapping[str, object] = field(default_factory=dict)
    extra_args: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ExplainerLaunchRequest:
    """What the host hands AR to build one explainer seat's launch.

    ``seat_marker`` is the host's name of the process environment entry that carries the seat id.
    """

    agent_id: str
    workspace: Path
    labels: Mapping[str, str]
    seat_marker: str


class HostReply(Protocol):
    """One host answer, read by the field names it states.

    A reply is a mapping of the host's own facts. This service reads one field of one answer --
    a send's delivery ``status`` -- and takes a create or a resume as done when it returns.
    """

    def get(self, key: str, /) -> object: ...


class ExplainerHost(Protocol):
    """What this module asks of the host: a seat with no turn, a message, an archive, its state.

    Every method that answers more than an acknowledgement answers a mapping of the host's own
    named facts. This service never reads past the seat it made (``agentId``) and one send's
    delivery ``status``: a create and a resume are taken as done when the host returns, and a send
    is held only when its reply says so.
    """

    def create_seat(
        self,
        *,
        agent_id: str,
        workspace: Path,
        title: str,
        capsule: str,
        labels: Mapping[str, str],
    ) -> HostReply | None: ...

    def send(
        self, agent_id: str, text: str, *, message_id: str | None = None
    ) -> HostReply | None: ...

    def resume(self, agent_id: str) -> HostReply | None: ...

    def cancel(self, agent_id: str, *, request_id: str) -> HostReply | None: ...

    def archive(self, agent_id: str) -> None: ...

    def seat_state(self, agent_id: str) -> str: ...

    def in_turn(self, agent_id: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class ExplainerSeatSupply:
    """What AR supplies to the host's explainer seats.

    ``selection`` resolves a repository's settings role and raises ``refusal`` when the runtime
    cannot honour it; ``launch`` builds and validates the seat's tool server; ``publish`` writes
    the seat's provenance record (best effort); ``refusal`` is the explainer's named refusal,
    which every refused seat operation raises.

    ``created_tool_server`` is the provenance's tool-server record of a seat this call created,
    from the server it was created with. ``held_tool_server`` is that record for a seat the host
    already held: it is called with the seat id, its workspace, the record the host keeps of the
    seat (or ``None``) and the server this call asked for, and names the command of the seat's own
    creation rather than the requested one.
    """

    selection: Callable[[str], LaunchSelection]
    launch: Callable[[ExplainerLaunchRequest], ToolServerSpec]
    publish: Callable[[Path, Mapping[str, object]], None]
    refusal: type[SeatRefusal]
    created_tool_server: Callable[[ToolServerSpec], dict[str, object]]
    held_tool_server: Callable[
        [str, Path, Mapping[str, object] | None, ToolServerSpec], dict[str, object]
    ]


@dataclass(frozen=True, slots=True)
class CatalogAnswer:
    """The host's launch catalogue as one read gave it: fresh parts laid over the saved last answer.

    ``agents`` are the public provider rows exactly as the launcher serves and records them;
    ``without_tool_servers`` names the providers the host reports as taking no tool server from
    it; ``discovery`` is the public provenance record (``source``, ``readAt`` and, for a fresh
    read, the failure text of a part that was not answered).
    """

    agents: tuple[dict[str, Any], ...]
    without_tool_servers: frozenset[str]
    discovery: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RoleProfiles:
    """The host's named agent profiles, from the operation's configuration read or one read.

    ``profiles`` are the host's public profile rows; ``read_at`` is when the host read them.
    """

    profiles: list[Any]
    read_at: str | None


@dataclass(frozen=True, slots=True)
class HostExtraArgs:
    """The extra arguments the host's provider map gives each harness.

    ``unread`` names the harnesses whose running map could not be read; their file map stands in,
    so the record says it is unread.
    """

    configured: dict[str, list[str]]
    unread: list[str]


@dataclass(frozen=True, slots=True)
class StatusRow:
    """What one row of the table says about the execution.

    ``None`` keeps what the receipt holds: its status, its detail, its ``canRevive`` flag. Only
    row 10 carries a result summary, and only row 1 marks the host unreachable. Rows 12 and 13
    are not in the packet's table: they keep the status and say what the runtime reports.
    """

    number: int
    status: str | None = None
    detail: str | None = None
    can_revive: bool | None = None
    summary: str | None = None
    host_unreachable: bool = False


@dataclass(frozen=True, slots=True)
class SeatLoad:
    """The host's answer to loading one seat's timeline; ``refusal`` is its words when it did not."""

    refusal: str | None


class SeatCreation(Protocol):
    """The seat writes of one launch inside the workspace the host opened for it.

    Each create answers the created seat as a ``created`` outcome; a host failure, including an
    unreadable answer, raises ``errors.HostCallFailure`` with its code.
    """

    def create(self, call: Mapping[str, Any]) -> LaunchOutcome:
        """Create the seat with its first message, as the stored call states it."""
        ...

    def create_unopened(self, call: Mapping[str, Any]) -> LaunchOutcome:
        """Create the seat without its first message, so its tool server can be confirmed."""
        ...

    def open_confirmed(self, call: Mapping[str, Any]) -> LaunchOutcome:
        """Hand an existing seat its first message once its tool server is confirmed."""
        ...

    def archive(self, agent_id: str) -> None:
        """Archive one seat this launch created."""
        ...


@dataclass(frozen=True, slots=True)
class SeatCreationContext:
    """What a launch continuation gets after the workspace opened and the caller admitted creation."""

    seats: SeatCreation
    predecessor_settled: bool
    workspace_preparation: str | None
    execution: LaunchExecutionPolicy


#: The roles continuation that creates, confirms and opens the seat (binding confirmation, one
#: retry); the adapter calls it in place of its own create.
type LaunchContinuation = Callable[
    [McpRuntimeConfig, dict[str, Any], SeatCreationContext], LaunchOutcome
]


@dataclass(frozen=True, slots=True)
class RegistrationFacts:
    """What AR's launch receipts say about role seats, for healing the host's seat registry.

    ``registrations`` holds the registration of every minted seat a receipt names, a current
    receipt's over a history receipt's; ``in_flight`` names seats whose launch is still starting
    or replayable; ``active`` names seats, unknown to the host, of tasks that are not resolved.
    """

    registrations: Mapping[str, SeatRegistration]
    in_flight: frozenset[str]
    active: frozenset[str]


#: Reads the receipt facts for the known seat ids; the flag asks for the ``active`` set too.
type RegistrationFactsReader = Callable[[McpRuntimeConfig, set[str], bool], RegistrationFacts]
#: The host-activity reconciliation the adapter's activity projection runs once per host boot.
type HostActivityReconcile = Callable[[McpRuntimeConfig], Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class HostCommand:
    """One command-line command the configured host installs, under its own established name."""

    name: str
    help: str
    add_arguments: Callable[[argparse.ArgumentParser], None]
    run: Callable[[argparse.Namespace], int]


@dataclass(frozen=True, slots=True)
class HostInstallReport:
    """The host part of a runtime installation.

    ``payload`` is the public ``host`` field of the runtime_install answer, rendered by the
    adapter exactly as published: configured or not, preview or provisioning, restart-required
    message and version notice. ``ok`` is that payload's own ``ok``.
    """

    ok: bool
    payload: dict[str, Any]


#: A read-only preview of the installation, or the installation itself.
type InstallIntent = Literal["preview", "install"]


@dataclass(frozen=True, slots=True)
class HostAuthorityWrite:
    """What establishing the host block in the authority file did: its state, file and change."""

    state: str
    path: str
    changed: bool


@dataclass(frozen=True, slots=True)
class HostProvisionReport:
    """The host's own account of one provisioning run, as the first run records it.

    The values are the published report's own: ``daemon`` and ``changes`` are its JSON parts,
    shown and retained as given; ``error`` names the failed step when ``ok`` is false.
    """

    ok: bool
    changed: object
    daemon: object
    restart_required: tuple[str, ...]
    changes: object
    error: object


@dataclass(frozen=True, slots=True)
class HostPluginLoad:
    """The AR plug-in in the host's home: as installed, and as the host recorded loading it."""

    installed_path: Path
    installed_digest: str | None
    # The host's load record as read; a refusal shows it as it is.
    loaded_stamp: object

    @property
    def loaded_digest(self) -> object:
        stamp = self.loaded_stamp
        return stamp.get("plugin") if isinstance(stamp, dict) else None


#: The tick's usage read, as a composition root binds it.
type UsageRead = Callable[[McpRuntimeConfig, UsageReadBatch], object]


class ActivityReader[Snapshot](Protocol):
    """One projection's reader of the host's activity; it keeps its own boot identity."""

    def read(self, config: McpRuntimeConfig) -> Snapshot: ...


class HostExitHandle(Protocol):
    """A handle that becomes readable when the proved host process exits; closing releases it."""

    def fileno(self) -> int: ...
    def close(self) -> None: ...


#: The caller's admission, called after the host has the seat's workspace and right before it
#: creates the seat; on a true answer it has also announced the start, a false answer refuses.
type BeforeSeatCreate = Callable[[], bool]


@dataclass(frozen=True, slots=True)
class ProjectPlacement:
    """The master project a task seat's workspace belongs to: its folder, key and display name."""

    directory: str
    key: str
    name: str


@dataclass(frozen=True, slots=True)
class TaskPlacement:
    """The task a seat's workspace is grouped under: its key and display title."""

    key: str
    title: str


@dataclass(frozen=True, slots=True)
class WorkspacePlacement:
    """Where a seat runs: its folder and, for task work, its master project and task.

    A seat without a master project (a controller role's Projects seat) has neither; a seat with
    one always has its task.
    """

    folder: str
    project: ProjectPlacement | None = None
    task: TaskPlacement | None = None


@dataclass(frozen=True, slots=True)
class SeatChoices:
    """The catalogue choices the seat is created with; an empty choice is left to the provider.

    ``extra_arg_entries`` are the extra harness arguments the settings give this start, by name.
    """

    model: str | None = None
    effort: str | None = None
    mode: str | None = None
    feature_values: Mapping[str, Any] | None = None
    service_tier: str | None = None
    extra_arg_entries: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class SeatLaunch:
    """One admitted role seat start, every value computed by roles, for the host to encode.

    ``prompt`` is ``None`` for a held seat, which is created without its first message.
    ``tool_server`` is the seat's task-server definition, ``None`` when the provider takes none.
    ``role`` decides the host's per-tool approvals on that server. ``extra_arguments`` is the
    receipt's record of the extra arguments, ``None`` when there are none. ``host_denied_tools``
    are the rules the host's own configuration denies this provider; they are repeated in front of
    the product's rule.
    """

    agent_id: str
    request_id: str
    role: str
    provider: str
    title: str
    labels: Mapping[str, str]
    recovery_note: str
    prompt: str | None
    tool_server: Mapping[str, Any] | None
    placement: WorkspacePlacement
    choices: SeatChoices
    extra_arguments: Mapping[str, Any] | None = None
    host_denied_tools: tuple[str, ...] = ()
    parent_agent_id: str | None = None
    replaces_agent_id: str | None = None


class HostPort(Protocol):
    """The operations of the agent host, each reading its authority from ``config`` per use."""

    # Settings and status.
    def configured_host(self, config: McpRuntimeConfig) -> HostRuntime | None: ...
    def require_host(self, config: McpRuntimeConfig) -> HostRuntime: ...
    def runtime_server_id(self, config: McpRuntimeConfig) -> str | None: ...
    def observe_host(self, config: McpRuntimeConfig) -> HostObservation: ...
    def ensure_host(self, config: McpRuntimeConfig) -> HostObservation: ...

    # Seats.
    def read_seat(self, config: McpRuntimeConfig, agent_id: str) -> AgentReading: ...
    def read_live_seats(self, config: McpRuntimeConfig) -> LiveAgents: ...
    def resume_seat(self, config: McpRuntimeConfig, agent_id: str) -> ResumeOutcome: ...
    def running_subagents(self, config: McpRuntimeConfig, agent_id: str) -> int: ...
    def archive_seat(
        self, config: McpRuntimeConfig, agent_id: str, timeout_seconds: float | None = None
    ) -> SeatArchiveReply: ...
    def run_launch(
        self,
        config: McpRuntimeConfig,
        launch_call: Mapping[str, Any],
        *,
        before_create: BeforeSeatCreate,
        confirm: LaunchContinuation,
        execution: LaunchExecutionPolicy | None = None,
    ) -> LaunchOutcome: ...
    def build_launch(self, launch: SeatLaunch) -> dict[str, Any]:
        """The stored launch call (the opaque persisted ``replayRequest``) for one seat start."""
        ...

    def status_row(
        self, reading: AgentReading, previous_status: str, resume_refusal: str | None = None
    ) -> StatusRow: ...
    def probe_seat(
        self, config: McpRuntimeConfig, agent_id: str, timeout_seconds: float
    ) -> AgentReading: ...
    def load_seat(self, config: McpRuntimeConfig, agent_id: str) -> SeatLoad: ...
    def register_seat(
        self, config: McpRuntimeConfig, agent_id: str, registration: SeatRegistration
    ) -> bool: ...

    # Catalogue (inside ``catalog_operation`` one host read serves the operation).
    def catalog_scope(self, config: McpRuntimeConfig) -> tuple[str, ...]: ...
    def read_catalog(
        self, config: McpRuntimeConfig, scope: tuple[str, ...], *, refresh: bool
    ) -> CatalogAnswer: ...
    def read_saved_catalog(self, config: McpRuntimeConfig) -> CatalogAnswer: ...
    def read_selected_model(
        self, config: McpRuntimeConfig, target: tuple[str, str], scope: tuple[str, ...]
    ) -> dict[str, Any]: ...
    def read_role_profiles(self, config: McpRuntimeConfig) -> RoleProfiles: ...
    def unoffered_role_providers(self) -> frozenset[str]: ...
    def role_start_refusal(self) -> RolePreparationError: ...

    # Launch facts and the stored call (the call is the opaque persisted ``replayRequest``).
    def host_denied_tools(self, config: McpRuntimeConfig, provider: str) -> tuple[str, ...]: ...
    def host_extra_args(self, config: McpRuntimeConfig) -> HostExtraArgs: ...
    def excludes_tool_copy(self, provider: str | None, servers: tuple[str, ...]) -> bool: ...
    def keeps_tool_copy_out(self, record: object) -> bool: ...
    def starts_tool_server_at_create(self, provider: str) -> bool: ...
    def applied_launch(self, call: Mapping[str, Any]) -> dict[str, Any]: ...
    def owns_execution(self, execution: Mapping[str, Any]) -> bool: ...

    # Activity: the registry heal that runs before the activity snapshot is trusted.
    def role_registry_reconciler(self, facts: RegistrationFactsReader) -> HostActivityReconcile: ...

    def role_seats(self, config: McpRuntimeConfig) -> Mapping[str, SeatRegistration] | None: ...

    # Views.
    def seat_view(self, config: McpRuntimeConfig, agent_id: str | None) -> SeatView: ...
    def frame_embed(
        self, config: McpRuntimeConfig, dashboard_origin: str | None
    ) -> FrameEmbed | FrameRefusal: ...
    def explainer_host(
        self, config: McpRuntimeConfig, supply: ExplainerSeatSupply
    ) -> ExplainerHost: ...
    def frame_facts(
        self, config: McpRuntimeConfig, projects_folder: Callable[[], str]
    ) -> HostFrameFacts: ...

    # Messages. A send never raises a failed call: an unanswered send is an unreadable delivery.
    # The message check and the turn read raise ``HostCallFailure``.
    def send_message(self, config: McpRuntimeConfig, send: MessageSend) -> MessageDelivery: ...
    def seat_has_message(
        self, config: McpRuntimeConfig, agent_id: str, message_id: str
    ) -> bool: ...
    def read_turn(self, config: McpRuntimeConfig, query: TurnQuery) -> TurnRead: ...

    # Commands.
    def commands(self) -> tuple[HostCommand, ...]: ...

    # Preparation.
    def install_host(
        self, config: McpRuntimeConfig, intent: InstallIntent
    ) -> HostInstallReport: ...
    def host_authority_path(self, config: McpRuntimeConfig) -> Path: ...
    def establish_host_authority(self, config: McpRuntimeConfig) -> HostAuthorityWrite: ...
    def provision_host(self, config: McpRuntimeConfig) -> HostProvisionReport: ...
    def plugin_load(self, host: HostRuntime) -> HostPluginLoad: ...

    # Activity readers and the host's exit wake.
    def activity_reader(
        self,
        reconcile: HostActivityReconcile | None,
        supervisor_armed: Callable[[], bool] | None,
    ) -> ActivityReader[Any]: ...
    def open_exit_handle(self, activity_directory: Path) -> HostExitHandle | None: ...

    # Activity.
    def activity_directory(self, config: McpRuntimeConfig) -> Path | None: ...
    def seat_in_turn(self, config: McpRuntimeConfig, agent_id: str) -> bool: ...
    def turn_ended_agents(self, config: McpRuntimeConfig, seen: dict[str, str]) -> list[str]: ...
    def new_stamped_ends(self, config: McpRuntimeConfig, seen: dict[str, str]) -> list[str]: ...

    # Usage.
    def usage_record_path(self, config: McpRuntimeConfig) -> Path | None: ...
    def usage_read_batch(
        self, config: McpRuntimeConfig, seen: dict[str, str]
    ) -> UsageReadBatch: ...
    def read_usage(self, config: McpRuntimeConfig, batch: UsageReadBatch) -> object: ...
    def suppress_limits_for_live_turn(self, config: McpRuntimeConfig, agent_id: str) -> None: ...

    # Child processes.
    def child_environment(self, base: Mapping[str, str]) -> dict[str, str]: ...

    # Catalogue scope: one host read of the catalogue, role profiles and daemon configuration
    # serves a whole operation.
    def catalog_operation(self) -> AbstractContextManager[None]: ...


_SUPPLIER: list[Callable[[], HostPort]] = []
_BOUND: list[HostPort] = []


def bind_host_port(supplier: Callable[[], HostPort]) -> None:
    """Bind the process's agent host; the composition root calls this once, before any use.

    The supplier runs at the first host operation, so a process that never reaches the host
    never loads its adapter.
    """

    _SUPPLIER[:] = [supplier]
    _BOUND.clear()


def unbind_host_port() -> None:
    """Forget the bound host, so the next composition binds its own."""

    _SUPPLIER.clear()
    _BOUND.clear()


def host_port() -> HostPort:
    """The bound agent host; a process whose composition bound none is refused by name."""

    if not _BOUND:
        if not _SUPPLIER:
            raise HostPortUnbound("no agent host is bound in this process")
        _BOUND.append(_SUPPLIER[0]())
    return _BOUND[0]
