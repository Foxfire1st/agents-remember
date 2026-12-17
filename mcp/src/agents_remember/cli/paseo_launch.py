"""The Paseo side of one role launch: the agent's identity, title and labels, and the launch call.

Agents Remember chooses the agent id before it calls the runtime and stores the whole call in the
execution receipt. Running the stored call again converges on the same agent: the runtime returns
the agent that already carries the id. The call is three bridge commands in a fixed order: archive
the agent of the execution this launch replaces (when there is one), obtain the workspace of the
role's folder, and create the agent in it. The third command also sends the first message, once
the agent exists and its tool servers have had time to start, and a repeat sends it to an agent
that never received it; a first message the runtime did not take leaves the launch unresolved.
An agent whose closed session the runtime cannot open again before it ever got that message is
lost: the launch is closed as refused and names the agent, which the next launch archives.

The call also carries what the agent is given beside its first message: one tool-server
definition, the tool server of this build under a fixed name with the agent's binding in its
environment, and a short recovery note for the agent's system-level instructions. Both are the
same for every provider; the definition is left out only for a provider the runtime reports as
not accepting tool servers.

A role that another role agent starts carries that agent as its parent: the call names it to the
runtime, and the receipt records it.
"""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import agents_remember
from agents_remember.application.agent_binding import (
    EXCLUSION_MODE_SUPPLIED_MAP,
    OTHER_PRODUCT_TOOL_SERVER,
    TOOL_SERVER_NAME,
    AgentBinding,
    exclusion_agent_options,
    launch_server_exclusion,
)
from agents_remember.application.role_launch_context import RoleLaunchContext
from agents_remember.cli.paseo_bridge import PaseoBridgeFailure, bridge_call
from agents_remember.cli.paseo_seat_policy import preapproval_detail, preapproval_policy
from agents_remember.errors import RolePreparationError
from agents_remember.kernel._agentic_settings_core import EXTRA_ARGS_HARNESSES
from agents_remember.kernel.primitives.control_vocabulary import (
    AGENT_WITHOUT_MESSAGE_LOST,
    BRIDGE_INVALID_REPLY,
    BRIDGE_REFUSED,
    REPLAY_AGENT_MISSING,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import (
    BeforeSeatCreate,
    LaunchContinuation,
    ProjectPlacement,
    SeatChoices,
    SeatCreationContext,
    SeatLaunch,
    TaskPlacement,
    WorkspacePlacement,
)
from agents_remember.models.role_launch import LaunchExecutionPolicy, LaunchOutcome
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.worktrees.modules.quality.dagger_authority import HOST_REGISTRY_ROOT_ENV

PASEO_AGENT_KIND = "paseo-agent"
NATIVE_ANTIGRAVITY = "antigravity"
CURATOR_OBSERVER_PROVIDER = "ar-curator-observer"
NATIVE_ANTIGRAVITY_REPLAY_MISSING = REPLAY_AGENT_MISSING
# Package and source inspection of pinned @getpaseo/server / @getpaseo/client 0.17.4 together
# with cli/paseo_bridge.mjs (FIRST_MESSAGE_SUFFIX, sendFirstMessage, agentHasMessage) confirms
# opening prompts are sent under ``<effective_idempotencyKey>:first-message`` and queried via
# projected timeline user_message clientMessageId / messageId (INV-0TCWT9).
LAUNCH_IDEMPOTENCY_PREFIX = "ar-role-launch:"
FIRST_MESSAGE_SUFFIX = ":first-message"
# The labels every role agent carries; a task reference is `<repository>/<document path>`.
ROLE_LABEL = "ar.role"
REQUEST_LABEL = "ar.request-id"
SPRINT_LABEL = "ar.sprint-ref"
MASTER_LABEL = "ar.master-ref"
TASK_LABEL = "ar.task-ref"
# Paseo's limit for a title the caller sets.
_TITLE_LIMIT = 200
_TEXT_LIMIT = 800
RECOVERY_NOTE_LIMIT = 600
# A shortened part of a task reference keeps its leading id, at most this many characters of it.
_LONGEST_LEADING_ID = 12
# Variables that say where a process of this build may write: no index lock and no bytecode in
# the checkout it runs from, its own terminal multiplexer, its own registry of quality tools.
# ``XDG_CONFIG_HOME`` says where the build reads the user's settings, the roles and the host
# block among them (``kernel/primitives/user_settings_location.py``): an agent's tool server
# must read the file the launching process read, or its role tools address another host. A
# harness need not pass its environment on, so the definition carries each of them when the
# launching process has it, and never a value of its own.
_CARRIED_VARIABLES = (
    # The browser module the seat's publish step loads the page in. A seat whose server cannot see it
    # reaches `render` blind: the load refuses, nothing is published, and the page on screen is the
    # previous generation's. It is carried here for the same reason the cache directories are: the
    # server must run the host's own tools, not a second installation's.
    "AR_PLAYWRIGHT",
    "GIT_OPTIONAL_LOCKS",
    "PYTHONPYCACHEPREFIX",
    "TMUX_TMPDIR",
    HOST_REGISTRY_ROOT_ENV,
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
)
TOOL_SERVER_APPLIED = "tool server applied"
# How a definition plans to serve a seat. A receipt is written before any thread has run, so it
# names the plan, from this closed set, and says so by its field's name. How each thread is served
# is read from its ``server_info``, and a fallback's reason also from the seat-serving record.
PlannedServing = Literal["seat server", "own server", "unknown"]
# This build's definition: a forwarder, which joins the thread to the seat's one server.
PLANNED_SERVING: PlannedServing = "seat server"
_FORWARDER_FILE = ("mcp", "seat", "forwarder.py")
_PLAIN_SERVER = ("-m", "agents_remember.mcp")
# Beside a receipt's ``unknown``: why the command it applied names no plan.
UNKNOWN_COMMAND_REASON = (
    "the applied command is neither this product's forwarder nor its plain server"
)
TOOL_SERVER_NOT_SUPPORTED = "tool server not applied: not supported by provider"


@dataclass(frozen=True, slots=True)
class StartingAgent:
    """The role agent that starts another one: its agent id, its role, and the work it serves.

    ``subject`` is the id of the most specific task document of its binding, or ``Projects``.
    The three refs are the starter's own task references: the return address of the started
    agent names the parent's role with these references (MIK-R117 rule 10), so a return still
    reaches the role after the starter is replaced. ``identity`` is empty for every role; a leaf
    explainer's names the binding and the revision it speaks from (MIK-R211 v5, D607).
    """

    agent_id: str
    role: str
    subject: str
    sprint_ref: TaskDocumentRef | None = None
    master_ref: TaskDocumentRef | None = None
    task_ref: TaskDocumentRef | None = None
    identity: str = ""


def mint_agent_id() -> str:
    """The id of the agent a launch creates; the runtime accepts a caller-chosen UUID."""

    return str(uuid.uuid4())


def agent_title(context: RoleLaunchContext) -> str:
    """``<Role> · <id of the most specific task document>``; ``<Role> · Projects`` when taskless."""

    role = context.role.replace("-", " ").capitalize()
    subject = context.effective_task.document.id if context.effective_task else "Projects"
    return f"{role} · {subject}"[:_TITLE_LIMIT]


def agent_labels(context: RoleLaunchContext, request_id: uuid.UUID) -> dict[str, str]:
    """The role, each task reference of the selection, and the request id."""

    references = (
        (SPRINT_LABEL, context.sprint),
        (MASTER_LABEL, context.master),
        (TASK_LABEL, context.task),
    )
    return {
        ROLE_LABEL: context.role,
        REQUEST_LABEL: str(request_id),
        **{label: document.ref.key for label, document in references if document is not None},
    }


@dataclass(frozen=True, slots=True)
class RoleLaunch:
    """One launch as the dispatch route prepared it."""

    agent_id: str
    request_id: uuid.UUID
    context: RoleLaunchContext
    folder: str
    provider: str
    session_options: dict[str, Any]
    # The first message exactly as the agent receives it: the artifact line, then the content.
    prompt: str
    # The file the agent is told to write its report to.
    report_path: str
    # The reference of the handover artifact that holds the compiled first message.
    handover_artifact: dict[str, Any]
    # The settings file this build was started with; its tool server is started with the same.
    settings_file: Path
    # What the runtime reports about the provider.
    accepts_tool_servers: bool = True
    # The tool rules the host's configuration denies in this provider's options. A launch that
    # hands the host rules of its own repeats them (MIK-R132).
    host_denied_tools: tuple[str, ...] = ()
    # The agent of the closed execution this launch replaces on its selection.
    replaces_agent_id: str | None = None
    # The agent that started this role, which the runtime records as the new agent's parent.
    parent_agent_id: str | None = None
    # A held seat (MIK-R100 rule 2): the agent is created without a first message and
    # takes no turn until its first message opens it (rule 4). The prompt stays stored
    # as the seat's opening handover.
    held: bool = False


def agent_binding(launch: RoleLaunch) -> AgentBinding:
    """The agent id, role, task references, request id and report path of one launch."""

    context = launch.context
    return AgentBinding(
        agent_id=launch.agent_id,
        role=context.role,
        request_id=str(launch.request_id),
        report_path=launch.report_path,
        sprint_ref=context.sprint.ref if context.sprint else None,
        master_ref=context.master.ref if context.master else None,
        task_ref=context.task.ref if context.task else None,
    )


def tool_server_definition(settings_file: Path, binding: AgentBinding) -> dict[str, Any]:
    """The tool server of a seat as its harness starts it: this build's forwarder.

    Every provider that takes a tool server gets this one definition. Its command is the
    interpreter that runs this process and the forwarder's file. The forwarder joins the thread
    that started it to the seat's one server and starts that server when the seat has none.
    ``--seat`` names the seat; with the settings file it names the server's socket, so two seats
    never share a server.

    The forwarder runs isolated: the interpreter reads no ``PYTHON*`` variable, no site packages
    and nothing from the agent's folder, so a thread's start costs an interpreter start. The
    environment is for the server the forwarder starts, which gets it unchanged. The source path
    variable is always set: to this build's source tree when the package is a checkout outside
    the interpreter's own installation, and to nothing when the interpreter's own installation
    holds it, so that no inherited value puts another source tree in front.
    """

    interpreter = sys.executable
    if not interpreter:
        raise ValueError("This process cannot name its Python interpreter for the tool server.")
    package = launching_source_root()
    installed = package.is_relative_to(Path(sys.prefix).resolve())
    kept = {name: os.environ[name] for name in _CARRIED_VARIABLES if os.environ.get(name)}
    return {
        "type": "stdio",
        "command": interpreter,
        "args": [
            "-I",
            "-S",
            forwarder_file().as_posix(),
            "--seat",
            binding.agent_id,
            "--config",
            settings_file.as_posix(),
        ],
        "env": {
            "PYTHONPATH": "" if installed else package.parent.as_posix(),
            **kept,
            **binding.environment(),
        },
    }


def forwarder_file() -> Path:
    """The forwarder of this build: a file the interpreter runs by its path."""

    return launching_source_root().joinpath(*_FORWARDER_FILE)


def planned_serving(command: list[str]) -> PlannedServing:
    """How a tool-server command plans to serve its seat, read from the command alone.

    A forwarder of this product joins the seat's one server; the plain module of an earlier
    definition is a full server of each thread's own; any other command is not known here.
    """

    if any(Path(part).parts[-len(_FORWARDER_FILE) :] == _FORWARDER_FILE for part in command):
        return "seat server"
    if any(tuple(command[index : index + 2]) == _PLAIN_SERVER for index in range(len(command))):
        return "own server"
    return "unknown"


def launching_source_root() -> Path:
    """The package directory of this build, as its ``server_info`` reports it."""

    return Path(agents_remember.__file__).resolve().parent


def recovery_note(context: RoleLaunchContext, artifact: dict[str, Any]) -> str:
    """Role, task references, and where the complete first message is stored; no task content.

    The note never exceeds ``RECOVERY_NOTE_LIMIT`` characters, measured with the home folder's
    path counted as one character, as if spelled ``~`` (``_measured``). The locator it names and
    the SHA-256 are always complete; the locator is the product's own link of the report folder
    (:mod:`agents_remember.worktrees.role_handover_locator`), so its length does not depend on how
    deep that folder is, and its home-folder part is not counted, so neither does the measure.
    Task references that would not fit are shortened (``_fitted``).
    """

    references = [
        (label, document.ref.key)
        for label, document in (
            ("Sprint", context.sprint),
            ("Master", context.master),
            ("Task", context.task),
        )
        if document is not None
    ]

    def note(keys: list[str]) -> str:
        named = [f"{label} {key}." for (label, _key), key in zip(references, keys, strict=True)]
        return " ".join(
            [
                f"AR role agent: {context.role}.",
                *(named or ["No task reference."]),
                f"Assignment file: {artifact['path']} (SHA-256 {artifact['sha256']}).",
                "Reload that file whenever your assignment is not in your context.",
            ]
        )

    keys = [key for _label, key in references]
    home_part = _home_part(artifact["path"])
    room = RECOVERY_NOTE_LIMIT - _measured(note(["" for _key in keys]), home_part)
    text = note(_fitted(keys, room))
    if _measured(text, home_part) > RECOVERY_NOTE_LIMIT:
        raise ValueError(
            f"The recovery note of this launch cannot name its handover artifact within "
            f"{RECOVERY_NOTE_LIMIT} characters, with the home folder counted as one: the role's "
            "task references and the artifact's locator together exceed it. The locator has a "
            "fixed length besides the home folder, so the folder the handover lives in is not "
            "the cause."
        )
    return text


def _home_part(locator: str) -> int:
    """How many characters of ``locator`` are the home folder's path; 0 when it is not under it."""

    home = Path.home().as_posix().rstrip("/")
    return len(home) if home and locator.startswith(f"{home}/") else 0


def _measured(text: str, home_part: int) -> int:
    """The note's length with the locator's home-folder path counted as one character."""

    return len(text) - home_part + 1 if home_part else len(text)


def _fitted(references: list[str], room: int) -> list[str]:
    """The references as the note names them in ``room`` characters: whole, or shortened.

    The others are shortened before the most specific reference, the last one: it stays whole
    while the others can still be named in their shortest form, and is cut only by what is then
    still missing. A less specific reference may end at its task folder, whose document it
    names: its document name is given up before any folder's slug is cut, and comes back only
    when every folder is whole and the name fits whole.
    """

    lengths = [len(reference) for reference in references]
    if not references or sum(lengths) <= room:
        return references
    others, last = references[:-1], references[-1]
    floors = [len(_shortened(reference, 0, ends_at_folder=True)) for reference in others]
    folders = [
        len(_shortened(reference, len(reference) - 1, ends_at_folder=True)) for reference in others
    ]
    shortest = len(_shortened(last, 0, ends_at_folder=False))
    specific = min(len(last), max(room - sum(floors), shortest))
    widths = _shares(room - specific, floors, folders)
    spare = room - specific - sum(widths)
    for index in reversed(range(len(others))):
        missing = lengths[index] - widths[index]
        if widths[index] == folders[index] and 0 < missing <= spare:
            widths[index], spare = lengths[index], spare - missing
    return [
        *(
            _shortened(reference, width, ends_at_folder=True)
            for reference, width in zip(others, widths, strict=True)
        ),
        _shortened(last, specific, ends_at_folder=False),
    ]


def _shares(room: int, floors: list[int], caps: list[int]) -> list[int]:
    """Divide ``room`` among parts that each take at least their floor and at most their cap.

    The parts that need least are served first, so what they leave over goes to the others.
    """

    widths = list(floors)
    spare = room - sum(floors)
    wanting = sorted(
        (index for index in range(len(caps)) if caps[index] > floors[index]),
        key=lambda index: caps[index] - floors[index],
    )
    for served, index in enumerate(wanting):
        grant = min(caps[index] - floors[index], max(spare, 0) // (len(wanting) - served))
        widths[index] += grant
        spare -= grant
    return widths


def _shortened(reference: str, width: int, *, ends_at_folder: bool) -> str:
    """``reference`` in at most ``width`` characters, or in its shortest form if that is longer.

    The repository name stays whole. A part with a slug, a task folder or a numbered document,
    keeps at least its leading id and ends in an ellipsis where its slug was cut; the slugs get
    the room first. A part without a slug is never cut inside: it is whole, or at its shortest,
    or, as the document of a reference that may end at its folder, left out; that document is
    named only when every other part is whole.
    """

    if len(reference) <= width:
        return reference
    repository, *parts = reference.split("/")
    shortest = [
        ""
        if ends_at_folder and index == len(parts) - 1 and index > 0 and "_" not in part
        else part
        if len(_leading_id(part)) + 1 >= len(part)
        else f"{_leading_id(part)}…"
        for index, part in enumerate(parts)
    ]
    slugs = [index for index, part in enumerate(parts) if "_" in part]
    plain = sum(len(shortest[index]) + 1 for index in range(len(parts)) if shortest[index])
    slug_floor = sum(len(shortest[index]) for index in slugs)
    granted = _shares(
        width - len(repository) - plain + slug_floor,
        [len(shortest[index]) for index in slugs],
        [len(parts[index]) for index in slugs],
    )
    texts = list(shortest)
    for index, size in zip(slugs, granted, strict=True):
        texts[index] = parts[index] if size >= len(parts[index]) else f"{parts[index][: size - 1]}…"
    spare = width - len(repository) - sum(len(text) + 1 for text in texts if text)
    # A part that was left out, the document of a reference that ends at its folder, comes back
    # last, and only to a reference whose other parts are all whole.
    for index in sorted(range(len(parts)), key=lambda index: not shortest[index]):
        part = parts[index]
        others_whole = all(
            texts[other] == parts[other] for other in range(len(parts)) if other != index
        )
        missing = len(part) - len(texts[index]) + (0 if texts[index] else 1)
        if index not in slugs and 0 < missing <= spare and (shortest[index] or others_whole):
            texts[index], spare = part, spare - missing
    return "/".join([repository, *(text for text in texts if text)])


def _leading_id(part: str) -> str:
    """What identifies a folder or document among its siblings: the text before its slug."""

    head = part.split("_", 1)[0] if "_" in part else part.split(".", 1)[0]
    return head[:_LONGEST_LEADING_ID]


def seat_launch(launch: RoleLaunch) -> SeatLaunch:
    """The admitted values of one role launch, computed in the order its call reads them.

    The recovery note is checked before the tool server is defined, so a launch that cannot name
    its handover refuses first, as it always has.
    """

    context = launch.context
    title = agent_title(context)
    labels = agent_labels(context, launch.request_id)
    note = recovery_note(context, launch.handover_artifact)
    tool_server = (
        tool_server_definition(launch.settings_file, agent_binding(launch))
        if launch.accepts_tool_servers
        else None
    )
    return SeatLaunch(
        agent_id=launch.agent_id,
        request_id=str(launch.request_id),
        role=context.role,
        provider=launch.provider,
        title=title,
        labels=labels,
        recovery_note=note,
        prompt=None if launch.held else launch.prompt,
        tool_server=tool_server,
        placement=workspace_placement(context, launch.folder),
        choices=seat_choices(launch.session_options),
        extra_arguments=extra_arguments_record(launch) or None,
        host_denied_tools=launch.host_denied_tools,
        parent_agent_id=launch.parent_agent_id,
        replaces_agent_id=launch.replaces_agent_id,
    )


def seat_choices(options: dict[str, Any]) -> SeatChoices:
    """The session options as the create carries them: an empty option is no choice."""

    extra = options.get("extraArgs")
    entries = extra.get("entries") if isinstance(extra, dict) else None
    return SeatChoices(
        model=options.get("model") or None,
        effort=options.get("effort") or None,
        mode=options.get("mode") or None,
        feature_values=options.get("featureValues") or None,
        service_tier=options.get("serviceTier") or None,
        extra_arg_entries=entries or None,
    )


def workspace_placement(context: RoleLaunchContext, folder: str) -> WorkspacePlacement:
    """The seat's folder; a task seat is also placed in its master project under its task."""

    if context.master is None:
        return WorkspacePlacement(folder)
    task = context.effective_task
    assert task is not None
    return WorkspacePlacement(
        folder,
        ProjectPlacement(
            context.master.path.parent.resolve().as_posix(),
            context.master.ref.key,
            f"{context.master.document.id} · {context.master.document.title}",
        ),
        TaskPlacement(task.ref.key, f"{task.document.id} · {task.document.title}"),
    )


def extra_arguments_record(launch: RoleLaunch) -> dict[str, Any]:
    """The extra arguments the settings gave this launch, each with its source (MIK-R192 rule 7).

    The plan of the launch's resolution carries what it takes, what a role entry removed, and the
    role entries it does not take; this is the part the receipt records. A launch without them
    records nothing.
    """
    extra = launch.session_options.get("extraArgs")
    if not isinstance(extra, dict):
        return {}
    return {
        key: extra[key]
        for key in ("arguments", "removed", "notTaken", "notTakenReason", "hostConfiguration")
        if extra.get(key)
    }


def build_launch_call(launch: SeatLaunch) -> dict[str, Any]:
    """Everything needed to make, and to repeat, the runtime calls of one launch.

    Model, effort, mode and features go to the runtime at creation. A launch without a model leaves the choice to the
    provider. The first message, the recovery note and the tool-server definition are plain data
    in the call, so a repeat sends exactly what the first run sent. A held launch carries no
    first message: the runtime creates the agent and leaves it idle, and the stored prompt
    opens it later (MIK-R100 rules 2 and 4).
    """

    agent: dict[str, Any] = {
        "agentId": launch.agent_id,
        "idempotencyKey": f"{LAUNCH_IDEMPOTENCY_PREFIX}{launch.request_id}",
        "title": launch.title[:_TITLE_LIMIT],
        "labels": dict(launch.labels),
        "provider": launch.provider,
        "systemPrompt": launch.recovery_note,
    }
    if launch.prompt is not None:
        agent["prompt"] = launch.prompt
    if launch.tool_server is not None:
        agent["mcpServers"] = {TOOL_SERVER_NAME: dict(launch.tool_server)}
        policy = preapproval_policy(launch.provider, TOOL_SERVER_NAME, role=launch.role)
        if policy is not None:
            agent["toolPolicy"] = policy
    if launch.parent_agent_id:
        agent["parentAgentId"] = launch.parent_agent_id
    choices = launch.choices
    if choices.model:
        agent["model"] = choices.model
    if choices.effort:
        agent["thinkingOptionId"] = choices.effort
    if choices.mode:
        agent["modeId"] = choices.mode
    if choices.feature_values:
        agent["featureValues"] = dict(choices.feature_values)
    if choices.service_tier:
        # Merge, never replace: L71's accepted featureValues reach the create, and the
        # legacy tier knob only sets its own key (it wins that key as the explicit choice).
        agent["featureValues"] = {
            **(agent.get("featureValues") or {}),
            "service_tier": choices.service_tier,
        }
    # What keeps the product's other server out of this one agent (MIK-R132). The host reads
    # the provider options of the create request; the record beside the agent definition
    # stays with the product: the receipt keeps it and the role-start answer derives from it.
    # The extra harness arguments the settings state travel in the same provider options
    # (MIK-R192); the bridge admits them beside the rules, each in its own shape.
    servers = (TOOL_SERVER_NAME,) if launch.tool_server is not None else ()
    server_exclusion = launch_server_exclusion(
        launch.provider, servers=servers, denied_rules=launch.host_denied_tools
    )
    agent.update(
        _provider_options(
            exclusion_agent_options(server_exclusion, host_denied=launch.host_denied_tools),
            launch,
        )
    )
    return {
        **({"archiveAgentId": launch.replaces_agent_id} if launch.replaces_agent_id else {}),
        "workspace": workspace_call(launch.placement),
        "agent": agent,
        **({"extraArguments": dict(launch.extra_arguments)} if launch.extra_arguments else {}),
        **({"serverExclusion": server_exclusion} if server_exclusion is not None else {}),
    }


def _provider_options(options: dict[str, Any], launch: SeatLaunch) -> dict[str, Any]:
    """The create request's provider options, with the settings' extra arguments beside its rules."""
    entries = launch.choices.extra_arg_entries
    if not entries or launch.provider not in EXTRA_ARGS_HARNESSES:
        return options
    provider_options = dict(options.get("providerOptions") or {})
    provider_options["extraArgs"] = dict(entries)
    return {**options, "providerOptions": provider_options}


def workspace_call(placement: WorkspacePlacement) -> dict[str, Any]:
    """Stored native placement; controller roles retain their Projects workspace."""

    workspace: dict[str, Any] = {"cwd": placement.folder}
    if placement.project is not None:
        task = placement.task
        assert task is not None
        workspace.update(
            masterProject={
                "directory": placement.project.directory,
                "key": placement.project.key,
                "name": placement.project.name,
            },
            task={"key": task.key, "title": task.title},
        )
    return workspace


def exclusion_applied_agent(call: dict[str, Any]) -> dict[str, Any]:
    """The agent definition of a launch call as the host is handed it.

    The map of servers this build puts into a call holds the task server alone. A call that
    was saved by an earlier build, or supplied from elsewhere, may also hold servers of the
    user and an entry for the product's other server. Beside the task server that entry is a
    second copy of the product's tools, so it goes; a call recorded under the earlier build's
    mode loses it as it did then. Every other entry and every other key stays as it is, and a
    map that is empty afterwards is left out.
    """

    agent = dict(call["agent"])
    servers = agent.get("mcpServers")
    if not isinstance(servers, dict) or OTHER_PRODUCT_TOOL_SERVER not in servers:
        return agent
    exclusion = call.get("serverExclusion")
    recorded = isinstance(exclusion, dict) and exclusion.get("mode") == EXCLUSION_MODE_SUPPLIED_MAP
    if not recorded and TOOL_SERVER_NAME not in servers:
        return agent
    kept = {name: entry for name, entry in servers.items() if name != OTHER_PRODUCT_TOOL_SERVER}
    if kept:
        agent["mcpServers"] = kept
    else:
        del agent["mcpServers"]
    return agent


def agent_create_input(call: dict[str, Any], workspace_id: str) -> dict[str, Any]:
    """The bridge's agent-create input: the agent definition and its workspace.

    The record of what the launch applied stays with the product; the host reads none of it.
    """

    agent = exclusion_applied_agent(call)
    if agent.get("provider") == NATIVE_ANTIGRAVITY:
        # A saved native role may be reconciled with an existing agent. Only the bridge
        # can use its own lookup to decide whether the native create would be necessary.
        agent["existingOnly"] = True
    return {**agent, "workspaceId": workspace_id}


def native_antigravity_role_start_refusal() -> RolePreparationError:
    return RolePreparationError(
        "native-antigravity-task-server-unavailable",
        "Paseo's native antigravity plug-in drops the per-seat agents-remember-task server.",
        "Choose antigravity-acp to start this role.",
    )


def curator_observer_role_start_refusal() -> RolePreparationError:
    return RolePreparationError(
        "curator-observer-role-start-refused",
        "The internal ar-curator-observer Paseo provider is reserved for curator-pipeline seats "
        "and cannot be started directly as a role harness.",
        "Choose curator-pipeline (or a normal runnable harness) instead.",
    )


def applied_to_agent(call: dict[str, Any]) -> dict[str, Any]:
    """What a launch call gives the agent beside its first message, as the receipt records it.

    The plan is read from the command the call applies, not from this build's definition: a held
    seat that an earlier build queued opens with that build's command, and its receipt names the
    plan of that command.
    """

    agent = exclusion_applied_agent(call)
    definition = (agent.get("mcpServers") or {}).get(TOOL_SERVER_NAME)
    if definition is None:
        tool_server = {
            "name": TOOL_SERVER_NAME,
            "applied": False,
            "detail": TOOL_SERVER_NOT_SUPPORTED,
        }
    else:
        command = [definition["command"], *definition["args"]]
        plan = planned_serving(command)
        tool_server = {
            "name": TOOL_SERVER_NAME,
            "applied": True,
            "detail": TOOL_SERVER_APPLIED,
            "plannedServing": plan,
            **({"plannedServingReason": UNKNOWN_COMMAND_REASON} if plan == "unknown" else {}),
            "command": command,
            "environment": dict(definition["env"]),
            "sourceRoot": launching_source_root().as_posix(),
        }
    return {
        "toolServer": tool_server,
        "recoveryNote": agent["systemPrompt"],
        "assignmentReadGrant": _recorded_tool_grant(agent),
        **(
            {"serverExclusion": call["serverExclusion"]}
            if isinstance(call.get("serverExclusion"), dict)
            else {}
        ),
        # MIK-R192: every extra argument this start received, with its source, and the role
        # entries it did not take. A start without them records none.
        **(
            {"extraArguments": call["extraArguments"]}
            if isinstance(call.get("extraArguments"), dict)
            else {}
        ),
    }


def _recorded_tool_grant(agent: dict[str, Any]) -> dict[str, Any]:
    """Describe the grant carried in the stored call."""

    grants = agent.get("toolPolicy", {}).get("preapproved", [])
    detail = "This launch carries no per-tool approval."
    if grants:
        detail = preapproval_detail(agent["provider"])
    return {"server": TOOL_SERVER_NAME, "preapproved": grants, "detail": detail}


def run_launch_call(
    config: McpRuntimeConfig,
    call: dict[str, Any],
    *,
    before_create: BeforeSeatCreate,
    confirm: LaunchContinuation,
    execution: LaunchExecutionPolicy | None = None,
) -> LaunchOutcome:
    """Run a stored launch call and classify what the runtime answered.

    ``before_create`` is the caller's admission, asked once the workspace is confirmed and right
    before creation; ``confirm`` is the caller's continuation that creates, confirms and opens the
    seat through the seat writes this module hands it.
    """

    workspace = call.get("workspace")
    agent = call.get("agent")
    folder = workspace.get("cwd") if isinstance(workspace, dict) else None
    agent_id = agent.get("agentId") if isinstance(agent, dict) else None
    if (
        not isinstance(workspace, dict)
        or not isinstance(agent, dict)
        or not isinstance(folder, str)
        or not isinstance(agent_id, str)
    ):
        raise ValueError("The saved launch call is incomplete and cannot be repeated.")
    predecessor = call.get("archiveAgentId")
    predecessor_settled = not predecessor
    policy = execution or LaunchExecutionPolicy()
    try:
        if predecessor:
            _archive_launch_predecessor(config, predecessor)
            predecessor_settled = True
        # Persisted v1 calls contain only cwd; their original replay semantics stay exact.
        opened = bridge_call(config, "workspace-open", workspace)
        workspace_id = opened_workspace_id(opened, folder)
        if not before_create():
            return LaunchOutcome(
                kind="refused",
                code="leaf_closing",
                message="The leaf is closing; its prepared start cannot create an agent.",
                predecessor_settled=predecessor_settled,
            )
        return confirm(
            config,
            call,
            SeatCreationContext(
                seats=_BridgeSeats(config, workspace_id),
                predecessor_settled=predecessor_settled,
                workspace_preparation=opened.get("preparation"),
                execution=policy,
            ),
        )
    except PaseoBridgeFailure as error:
        if error.code == NATIVE_ANTIGRAVITY_REPLAY_MISSING:
            return LaunchOutcome(
                kind="refused",
                code=error.code,
                message=str(native_antigravity_role_start_refusal()),
                predecessor_settled=predecessor_settled,
            )
        lost = predecessor_settled and error.code == AGENT_WITHOUT_MESSAGE_LOST
        rejected_launch = predecessor_settled and error.code == BRIDGE_REFUSED
        return LaunchOutcome(
            kind="refused" if lost or rejected_launch else "no-answer",
            code=error.code,
            message=str(error)[:_TEXT_LIMIT],
            predecessor_settled=predecessor_settled,
            lost_agent_id=agent_id if lost else None,
        )


def _archive_launch_predecessor(config: McpRuntimeConfig, predecessor: str) -> None:
    reply = bridge_call(config, "agent-archive", {"agentId": predecessor})
    if reply.get("agentId") == predecessor and (
        reply.get("archived") is True or reply.get("found") is False
    ):
        return
    raise PaseoBridgeFailure(
        BRIDGE_INVALID_REPLY, f"The archive of predecessor agent {predecessor} was not confirmed."
    )


def opened_workspace_id(reply: dict[str, Any], folder: str) -> str:
    workspace = reply.get("workspace")
    workspace_id = workspace.get("id") if isinstance(workspace, dict) else None
    directory = workspace.get("directory") if isinstance(workspace, dict) else None
    if not _is_text(workspace_id) or not _is_text(directory):
        raise PaseoBridgeFailure(
            BRIDGE_INVALID_REPLY, "The Paseo bridge returned an unreadable workspace."
        )
    assert isinstance(workspace_id, str) and isinstance(directory, str)
    if Path(directory).resolve() != Path(folder).resolve():
        # An agent in this workspace would run in another folder than the role is entitled to.
        raise PaseoBridgeFailure(
            BRIDGE_REFUSED,
            f"The Paseo runtime answered with the workspace of {directory} for {folder}.",
        )
    return workspace_id


def _base_idempotency_key(request_id: str, receipt: Mapping[str, Any] | None) -> str:
    if isinstance(receipt, Mapping):
        replay = receipt.get("replayRequest")
        agent = replay.get("agent") if isinstance(replay, dict) else None
        raw_key = agent.get("idempotencyKey") if isinstance(agent, dict) else None
        if isinstance(raw_key, str) and raw_key:
            return raw_key
    return f"{LAUNCH_IDEMPOTENCY_PREFIX}{request_id}"


def opening_first_message_id(
    request_id: str,
    original_agent_id: str,
    candidate_id: str,
    *,
    base_idempotency_key: str | None = None,
    receipt: Mapping[str, Any] | None = None,
) -> str:
    """Compute Paseo's ``<effective_idempotencyKey>:first-message`` ID for attempt 1 or retry 2.

    Derived from package and source inspection of pinned ``@getpaseo/server`` 0.17.4 and
    ``cli/paseo_bridge.mjs`` (``FIRST_MESSAGE_SUFFIX`` / ``sendFirstMessage`` / ``agentHasMessage``)
    paired with ``role_launch_confirmation._retry_launch_call`` (``:retry-1`` / ``:open-retry-1``).
    """
    effective_base = base_idempotency_key or _base_idempotency_key(request_id, receipt)
    if candidate_id == original_agent_id:
        return f"{effective_base}{FIRST_MESSAGE_SUFFIX}"
    suffix = ":open-retry-1" if effective_base.endswith(":retry-1") else ":retry-1"
    return f"{effective_base}{suffix}{FIRST_MESSAGE_SUFFIX}"


def _applied_from_agent(agent: Mapping[str, Any]) -> dict[str, Any] | None:
    provider = agent.get("provider")
    if not isinstance(provider, str) or not provider:
        return None
    applied: dict[str, Any] = {"id": provider}
    for key, source in (
        ("model", "model"),
        ("effort", "thinkingOptionId"),
        ("serviceTier", "serviceTier"),
        ("mode", "modeId"),
    ):
        value = agent.get(source)
        if isinstance(value, str) and value:
            applied[key] = value
    if agent.get("featureValues"):
        applied["featureValues"] = agent["featureValues"]
    return applied


def _resolve_adopted_workspace(
    config: McpRuntimeConfig,
    replay_request: Mapping[str, Any] | None,
    server_id: Any,
    workspace_id: Any,
) -> tuple[Any, Any, str | None]:
    if (_is_text(server_id) and _is_text(workspace_id)) or not isinstance(replay_request, Mapping):
        return server_id, workspace_id, None
    workspace = replay_request.get("workspace")
    folder = workspace.get("cwd") if isinstance(workspace, dict) else None
    if not isinstance(workspace, dict) or not isinstance(folder, str) or not folder:
        return server_id, workspace_id, None
    try:
        opened = bridge_call(config, "workspace-open", workspace)
        resolved_ws = (
            workspace_id if _is_text(workspace_id) else opened_workspace_id(opened, folder)
        )
        resolved_srv = server_id if _is_text(server_id) else opened.get("serverId")
    except PaseoBridgeFailure as error:
        return None, None, str(error)
    return resolved_srv, resolved_ws, None


def adopted_execution(
    config: McpRuntimeConfig,
    agent_id: str,
    *,
    prior_execution: Mapping[str, Any] | None = None,
    replay_request: Mapping[str, Any] | None = None,
    fallback_applied: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    """Read Paseo's execution identity for a crash-adopted seat so downstream readers own it."""
    try:
        reply = bridge_call(config, "agent-get", {"agentId": agent_id})
    except PaseoBridgeFailure as error:
        return None, None, str(error)
    agent = reply.get("agent")
    if not isinstance(agent, dict) or agent.get("id") != agent_id:
        return None, None, f"The Paseo runtime did not return agent {agent_id} for adoption."
    prior = prior_execution if isinstance(prior_execution, Mapping) else {}
    server_id = reply.get("serverId") if _is_text(reply.get("serverId")) else prior.get("serverId")
    workspace_id = (
        agent.get("workspaceId") if _is_text(agent.get("workspaceId")) else prior.get("workspaceId")
    )
    server_id, workspace_id, ws_err = _resolve_adopted_workspace(
        config, replay_request, server_id, workspace_id
    )
    if ws_err is not None:
        return None, None, ws_err
    if not _is_text(server_id) or not _is_text(workspace_id):
        return (
            None,
            None,
            f"The Paseo runtime returned an incomplete execution identity for {agent_id}.",
        )
    execution = {
        "kind": PASEO_AGENT_KIND,
        "serverId": str(server_id),
        "workspaceId": str(workspace_id),
        "agentId": agent_id,
    }
    return execution, _applied_from_agent(agent) or fallback_applied, None


def _created_outcome(reply: dict[str, Any], agent_id: str, workspace_id: str) -> LaunchOutcome:
    agent = reply.get("agent")
    server_id = reply.get("serverId")
    applied = _applied_from_agent(agent) if isinstance(agent, dict) else None
    if (
        not isinstance(agent, dict)
        or agent.get("id") != agent_id
        or not isinstance(server_id, str)
        or not server_id
        or applied is None
    ):
        raise PaseoBridgeFailure(
            BRIDGE_INVALID_REPLY, "The Paseo bridge returned an unreadable agent."
        )
    agent_workspace = agent.get("workspaceId")
    creation_error = reply.get("creationError")
    return LaunchOutcome(
        kind="created",
        execution={
            "kind": PASEO_AGENT_KIND,
            "serverId": server_id,
            "workspaceId": (
                agent_workspace
                if isinstance(agent_workspace, str) and agent_workspace
                else workspace_id
            ),
            "agentId": agent_id,
        },
        applied=applied,
        warning=(
            f"The Paseo runtime reported an error although the agent exists: {creation_error}"[
                :_TEXT_LIMIT
            ]
            if _is_text(creation_error)
            else None
        ),
    )


@dataclass(frozen=True, slots=True)
class _BridgeSeats:
    """The seat writes of one launch in the workspace the bridge opened for it.

    Each write is one ``agent-create`` or ``agent-archive`` command of this module's bridge
    binding; an unreadable created agent raises the bridge failure the launch classifies.
    """

    config: McpRuntimeConfig
    workspace_id: str

    def create(self, call: Mapping[str, Any]) -> LaunchOutcome:
        return self._created(call, agent_create_input(dict(call), self.workspace_id))

    def create_unopened(self, call: Mapping[str, Any]) -> LaunchOutcome:
        payload = agent_create_input(dict(call), self.workspace_id)
        payload.pop("prompt", None)
        return self._created(call, payload)

    def open_confirmed(self, call: Mapping[str, Any]) -> LaunchOutcome:
        payload = {**agent_create_input(dict(call), self.workspace_id), "skipToolServerWait": True}
        return self._created(call, payload)

    def archive(self, agent_id: str) -> None:
        bridge_call(self.config, "agent-archive", {"agentId": agent_id})

    def _created(self, call: Mapping[str, Any], payload: dict[str, Any]) -> LaunchOutcome:
        agent_id = str(call["agent"]["agentId"])
        reply = bridge_call(self.config, "agent-create", payload)
        return _created_outcome(reply, agent_id, self.workspace_id)


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value)
