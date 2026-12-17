"""The Paseo adapter of the agent-host port: every host operation, answered by the Paseo bridge.

The adapter is the one module that reaches Paseo for the rest of the product. It wraps the
existing native bindings and keeps their wire semantics: the same bridge commands, the same
timeouts, failure codes and receipts. Each native function is looked up through its module at
call time, so a test that replaces a native binding replaces it for the adapter too.
"""

from __future__ import annotations

import argparse
import os
import select
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from agents_remember.application import agent_binding
from agents_remember.cli import (
    paseo_bridge,
    paseo_catalog_reader,
    paseo_explainer_host,
    paseo_frame,
    paseo_launch,
    paseo_role_registry,
    paseo_runtime,
    paseo_seat_policy,
    paseo_status,
    provider_limit_hold,
)
from agents_remember.errors import PaseoRuntimeFailure, RolePreparationError
from agents_remember.kernel._agentic_settings_core import EXTRA_ARGS_HARNESSES
from agents_remember.kernel.primitives import host_environment, paseo_authority
from agents_remember.kernel.primitives.control_vocabulary import (
    BRIDGE_REFUSED,
    BRIDGE_TIMEOUT,
    SEND_OUTCOME_UNKNOWN,
)
from agents_remember.kernel.primitives.paseo_runtime_settings import PaseoRuntimeSettings
from agents_remember.kernel.primitives.runtime_config import (
    McpRuntimeConfig,
    configured_paseo_runtime,
)
from agents_remember.kernel.primitives.user_settings_location import user_settings_path
from agents_remember.models.host.port import (
    ActivityReader,
    AgentReading,
    BeforeSeatCreate,
    CatalogAnswer,
    ExplainerHost,
    ExplainerSeatSupply,
    FrameEmbed,
    FrameRefusal,
    HostActivityReconcile,
    HostAuthorityWrite,
    HostCommand,
    HostExitHandle,
    HostExtraArgs,
    HostFrameFacts,
    HostInstallReport,
    HostObservation,
    HostPluginLoad,
    HostProvisionReport,
    HostRuntime,
    InstallIntent,
    LaunchContinuation,
    LiveAgents,
    MessageDelivery,
    MessageSend,
    RegistrationFactsReader,
    ResumeOutcome,
    RoleProfiles,
    SeatArchiveReply,
    SeatLaunch,
    SeatLoad,
    SeatRegistration,
    SeatView,
    StatusRow,
    TurnQuery,
    TurnRead,
    UsageReadBatch,
)
from agents_remember.models.role_launch import LaunchExecutionPolicy, LaunchOutcome
from agents_remember.serving.paseo import (
    paseo_daemon_config,
    paseo_install,
    paseo_plugin_files,
    paseo_process_record,
    paseo_provision,
    paseo_remedy,
    paseo_start,
    provider_limits,
)
from agents_remember.serving.projections import host_activity

# An agent-send the bridge could not finish may still have been taken; its detail says so once.
_SEND_UNCERTAIN = " It is not known whether the message was delivered."
_UNREADABLE_DELIVERY = "The Paseo bridge returned an unreadable delivery answer."


def _flag(reply: Mapping[str, Any], key: str) -> bool | None:
    value = reply.get(key)
    return value if isinstance(value, bool) else None


# The host's commands read their native module at call time, so a patch on it applies.
def _runtime_arguments(parser: argparse.ArgumentParser) -> None:
    paseo_runtime.add_arguments(parser)


def _run_runtime(args: argparse.Namespace) -> int:
    return paseo_runtime.run(args)


def _limit_arguments(parser: argparse.ArgumentParser) -> None:
    provider_limit_hold.add_arguments(parser)


def _run_limits(args: argparse.Namespace) -> int:
    return provider_limit_hold.run(args)


class _PidfdExitHandle:
    """The pidfd of the proved host process: readable once that process exits."""

    __slots__ = ("_fd",)

    def __init__(self, fd: int) -> None:
        self._fd = fd

    def fileno(self) -> int:
        return self._fd

    def close(self) -> None:
        os.close(self._fd)


class PaseoHost:
    """The agent host as the configured Paseo runtime answers for it."""

    # Settings and status.
    def configured_host(self, config: McpRuntimeConfig) -> HostRuntime | None:
        settings = configured_paseo_runtime(config)
        return None if settings is None else HostRuntime(settings.home, settings.listen)

    def require_host(self, config: McpRuntimeConfig) -> HostRuntime:
        settings = paseo_bridge.require_bridge_runtime(config)
        return HostRuntime(settings.home, settings.listen)

    def runtime_server_id(self, config: McpRuntimeConfig) -> str | None:
        named = paseo_bridge.bridge_call(config, "runtime-info", {}).get("serverId")
        return named if isinstance(named, str) and named else None

    def observe_host(self, config: McpRuntimeConfig) -> HostObservation:
        return paseo_start.observe_host(config)

    def ensure_host(self, config: McpRuntimeConfig) -> HostObservation:
        return paseo_start.ensure_host(config)

    # Seats.
    def read_seat(self, config: McpRuntimeConfig, agent_id: str) -> AgentReading:
        return paseo_status.read_agent(config, agent_id)

    def read_live_seats(self, config: McpRuntimeConfig) -> LiveAgents:
        return paseo_status.read_live_agents(config)

    def resume_seat(self, config: McpRuntimeConfig, agent_id: str) -> ResumeOutcome:
        return paseo_status.resume_agent(config, agent_id)

    def running_subagents(self, config: McpRuntimeConfig, agent_id: str) -> int:
        return host_activity.running_subagents(config, agent_id)

    def archive_seat(
        self, config: McpRuntimeConfig, agent_id: str, timeout_seconds: float | None = None
    ) -> SeatArchiveReply:
        # The budget goes only when given, so the bridge's own default applies otherwise.
        budget = {} if timeout_seconds is None else {"timeout_seconds": timeout_seconds}
        reply = paseo_bridge.bridge_call(config, "agent-archive", {"agentId": agent_id}, **budget)
        reason = reply.get("reason")
        named = reply.get("agentId")
        return SeatArchiveReply(
            agent_id=named if isinstance(named, str) else None,
            found=_flag(reply, "found"),
            archived=_flag(reply, "archived"),
            already_archived=_flag(reply, "alreadyArchived"),
            reason=reason if isinstance(reason, str) and reason else None,
            text=reason if isinstance(reason, str) and reason else repr(reply),
        )

    def run_launch(
        self,
        config: McpRuntimeConfig,
        launch_call: Mapping[str, Any],
        *,
        before_create: BeforeSeatCreate,
        confirm: LaunchContinuation,
        execution: LaunchExecutionPolicy | None = None,
    ) -> LaunchOutcome:
        return paseo_launch.run_launch_call(
            config,
            dict(launch_call),
            before_create=before_create,
            confirm=confirm,
            execution=execution,
        )

    def build_launch(self, launch: SeatLaunch) -> dict[str, Any]:
        return paseo_launch.build_launch_call(launch)

    def role_registry_reconciler(self, facts: RegistrationFactsReader) -> HostActivityReconcile:
        return paseo_role_registry.RoleRegistryActivityReader(facts)

    # Catalogue reads.
    def read_catalog(
        self, config: McpRuntimeConfig, scope: tuple[str, ...], *, refresh: bool
    ) -> CatalogAnswer:
        return paseo_catalog_reader.read_catalog(config, scope, refresh=refresh)

    def read_saved_catalog(self, config: McpRuntimeConfig) -> CatalogAnswer:
        return paseo_catalog_reader.read_saved_catalog(config)

    def read_selected_model(
        self, config: McpRuntimeConfig, target: tuple[str, str], scope: tuple[str, ...]
    ) -> dict[str, Any]:
        return paseo_catalog_reader.question_features(config, target, scope)

    def read_role_profiles(self, config: McpRuntimeConfig) -> RoleProfiles:
        return paseo_catalog_reader.read_role_profiles(config)

    def role_seats(self, config: McpRuntimeConfig) -> Mapping[str, SeatRegistration] | None:
        activity = host_activity.activity_directory(config)
        if activity is None or not activity.parent.is_dir():
            return None
        return {
            seat: SeatRegistration(record["role"], record["task"], record["reportPath"])
            for seat, record in paseo_plugin_files.read_role_agents(activity.parent).items()
        }

    # Views.
    def seat_view(self, config: McpRuntimeConfig, agent_id: str | None) -> SeatView:
        # A bridge failure wins over an empty embed list, and a blank agent makes no host call.
        try:
            settings = configured_paseo_runtime(config)
        except ValueError as error:
            return SeatView(None, str(error))
        server_id: str | None = None
        if settings is not None and agent_id:
            try:
                server_id = self.runtime_server_id(config)
            except paseo_bridge.PaseoBridgeFailure as error:
                return SeatView(None, str(error))
        address, detail = chat_address(settings, server_id, agent_id)
        return SeatView(address, detail)

    def frame_embed(
        self, config: McpRuntimeConfig, dashboard_origin: str | None
    ) -> FrameEmbed | FrameRefusal:
        try:
            settings = configured_paseo_runtime(config)
        except ValueError as error:
            return FrameRefusal("unreachable", str(error))
        if settings is None:
            return FrameRefusal(
                "not-configured", f"{user_settings_path()} has no paseoRuntime block"
            )
        base = paseo_frame.frame_base_url_for(settings, dashboard_origin)
        if base is None:
            return FrameRefusal(
                "origin-not-listed",
                f"{dashboard_origin or 'the origin of this request'} is not a dashboard origin in "
                "paseoRuntime.embed",
            )
        return FrameEmbed(base, paseo_remedy.provision_command(settings))

    def explainer_host(
        self, config: McpRuntimeConfig, supply: ExplainerSeatSupply
    ) -> ExplainerHost:
        return paseo_explainer_host.PaseoExplainerHost(config, supply)

    def frame_facts(
        self, config: McpRuntimeConfig, projects_folder: Callable[[], str]
    ) -> HostFrameFacts:
        return paseo_frame.host_frame_facts(config, projects_folder)

    # Messages.
    def send_message(self, config: McpRuntimeConfig, send: MessageSend) -> MessageDelivery:
        payload = _send_payload(send)
        for attempt in (1, 2):
            try:
                reply = paseo_bridge.bridge_call(config, "agent-send", payload)
            except paseo_bridge.PaseoBridgeFailure as error:
                if error.code != BRIDGE_REFUSED:
                    return _unanswered_send(error)
                if attempt == 1:
                    # The recipient's turn changed under the send: the same send goes once more.
                    continue
                return MessageDelivery(readable=True, refused="busy", detail=str(error))
            return _message_delivery(reply.get("delivery"))
        raise AssertionError("both send attempts returned above")

    def seat_has_message(self, config: McpRuntimeConfig, agent_id: str, message_id: str) -> bool:
        reply = paseo_bridge.bridge_call(
            config, "agent-has-message", {"agentId": agent_id, "messageId": message_id}
        )
        return reply.get("present") is True

    def read_turn(self, config: McpRuntimeConfig, query: TurnQuery) -> TurnRead:
        payload: dict[str, Any] = {"agentId": query.agent_id, "messageId": query.message_id}
        if query.turn_id:
            payload["turnId"] = query.turn_id
        if query.steered:
            payload["steered"] = True
        payload["waitMs"] = query.wait_ms
        return _turn_read(paseo_bridge.bridge_call(config, "agent-wait", payload).get("wait"))

    def status_row(
        self, reading: AgentReading, previous_status: str, resume_refusal: str | None = None
    ) -> StatusRow:
        return paseo_status.status_row(reading, previous_status, resume_refusal)

    def probe_seat(
        self, config: McpRuntimeConfig, agent_id: str, timeout_seconds: float
    ) -> AgentReading:
        reply = paseo_bridge.bridge_call(
            config, "agent-state", {"agentId": agent_id}, timeout_seconds=timeout_seconds
        )
        return paseo_status._reading(reply, agent_id)

    def load_seat(self, config: McpRuntimeConfig, agent_id: str) -> SeatLoad:
        reply = paseo_bridge.bridge_call(config, "agent-resume", {"agentId": agent_id})
        resume = reply.get("resume")
        if not isinstance(resume, dict):
            return SeatLoad("the host answered the resume without a resume report")
        if reply.get("agent") is None:
            return SeatLoad("the host has no such agent")
        if resume.get("attempted") and not resume.get("resumed"):
            detail = resume.get("error") or "the host did not resume the agent"
            return SeatLoad(str(detail)[:800])
        return SeatLoad(None)

    def register_seat(
        self, config: McpRuntimeConfig, agent_id: str, registration: SeatRegistration
    ) -> bool:
        # Registration is best effort: no failure to read the settings or to write the host's
        # registry stops the caller.
        try:
            runtime = configured_paseo_runtime(config)
        except Exception:
            return False
        if runtime is None:
            return False
        try:
            return paseo_plugin_files.publish_role_agent(
                runtime.home,
                agent_id,
                {
                    "role": registration.role,
                    "task": registration.task,
                    "reportPath": registration.report_path,
                },
            )
        except Exception:
            return False

    # Catalogue facts that need no host read.
    def catalog_scope(self, config: McpRuntimeConfig) -> tuple[str, ...]:
        return paseo_bridge.paseo_catalog_scope(config)

    def unoffered_role_providers(self) -> frozenset[str]:
        return frozenset({paseo_launch.NATIVE_ANTIGRAVITY, paseo_launch.CURATOR_OBSERVER_PROVIDER})

    def role_start_refusal(self) -> RolePreparationError:
        return paseo_launch.native_antigravity_role_start_refusal()

    # Launch facts.
    def host_denied_tools(self, config: McpRuntimeConfig, provider: str) -> tuple[str, ...]:
        runtime = configured_paseo_runtime(config)
        if runtime is None:
            return ()
        return paseo_daemon_config.provider_denied_tools(runtime.home, provider)

    def host_extra_args(self, config: McpRuntimeConfig) -> HostExtraArgs:
        runtime = configured_paseo_runtime(config)
        configured: dict[str, list[str]] = {}
        unread: list[str] = []
        for harness in sorted(EXTRA_ARGS_HARNESSES):
            try:
                configured[harness] = list(
                    paseo_daemon_config.host_provider_extra_args(
                        config, harness, read_config=paseo_bridge.daemon_configuration
                    )
                )
            except PaseoRuntimeFailure:
                configured[harness] = (
                    list(paseo_daemon_config.provider_extra_args(runtime.home, harness))
                    if runtime is not None
                    else []
                )
                unread.append(harness)
        return HostExtraArgs(configured, unread)

    def excludes_tool_copy(self, provider: str | None, servers: tuple[str, ...]) -> bool:
        return agent_binding.launch_server_exclusion(provider, servers=servers) is not None

    def keeps_tool_copy_out(self, record: object) -> bool:
        return agent_binding.exclusion_keeps_copy_out(record)

    def starts_tool_server_at_create(self, provider: str) -> bool:
        return paseo_seat_policy.provider_starts_tool_server_at_create(provider)

    def applied_launch(self, call: Mapping[str, Any]) -> dict[str, Any]:
        return paseo_launch.applied_to_agent(dict(call))

    def owns_execution(self, execution: Mapping[str, Any]) -> bool:
        return execution.get("kind") == paseo_launch.PASEO_AGENT_KIND

    # Commands: the established names, help and options of the host's own commands.
    def commands(self) -> tuple[HostCommand, ...]:
        return (
            HostCommand(
                "paseo",
                "Provision, inspect or stop the pinned Paseo runtime the settings describe.",
                _runtime_arguments,
                _run_runtime,
            ),
            HostCommand(
                "provider-limits",
                "Inspect, suppress, or unsuppress active provider-limit windows.",
                _limit_arguments,
                _run_limits,
            ),
        )

    # Preparation.
    def install_host(self, config: McpRuntimeConfig, intent: InstallIntent) -> HostInstallReport:
        report = paseo_install.install_host(config, intent == "preview")
        return HostInstallReport(ok=bool(report["ok"]), payload=report)

    def host_authority_path(self, config: McpRuntimeConfig) -> Path:
        return paseo_authority.authority_settings_path(config.config_path)

    def establish_host_authority(self, config: McpRuntimeConfig) -> HostAuthorityWrite:
        written = paseo_authority.establish_authority_paseo_runtime(config)
        return HostAuthorityWrite(written["state"], written["path"], written["changed"])

    def provision_host(self, config: McpRuntimeConfig) -> HostProvisionReport:
        settings = configured_paseo_runtime(config)
        if settings is None:
            path = paseo_authority.authority_settings_path(config.config_path)
            raise PaseoRuntimeFailure(
                "settings_invalid", "host", f"{path} has no paseoRuntime block"
            )
        report = paseo_provision.provision_for_install(settings)
        return HostProvisionReport(
            ok=bool(report.get("ok")),
            changed=report.get("changed"),
            daemon=report.get("daemon"),
            restart_required=tuple(report.get("restartRequired") or ()),
            changes=report.get("changes"),
            error=report.get("error"),
        )

    def plugin_load(self, host: HostRuntime) -> HostPluginLoad:
        stamp = paseo_plugin_files.read_loaded_stamp(host.home)
        path = paseo_plugin_files.installed_plugin_path(host.home)
        return HostPluginLoad(path, paseo_plugin_files.tree_digest(path), stamp)

    # Activity readers and the host's exit wake.
    def activity_reader(
        self,
        reconcile: HostActivityReconcile | None,
        supervisor_armed: Callable[[], bool] | None,
    ) -> ActivityReader[Any]:
        return host_activity.HostActivityInput(reconcile, supervisor_armed)

    def open_exit_handle(self, activity_directory: Path) -> HostExitHandle | None:
        """Bind the proved process, then prove it again after opening its stable handle."""
        home = activity_directory.parent
        record = paseo_process_record.inspect_record(
            home, "host activity", paseo_process_record.read_process
        )
        if record.kind != "own" or record.pid is None:
            return None
        fd = os.pidfd_open(record.pid, 0)
        try:
            proved = paseo_process_record.inspect_record(
                home, "host activity", paseo_process_record.read_process
            )
            exited = select.poll()
            exited.register(fd, select.POLLIN)
            if proved.kind != "own" or proved.pid != record.pid or exited.poll(0):
                os.close(fd)
                return None
            return _PidfdExitHandle(fd)
        except BaseException:
            os.close(fd)
            raise

    # Activity.
    def activity_directory(self, config: McpRuntimeConfig) -> Path | None:
        return host_activity.activity_directory(config)

    def seat_in_turn(self, config: McpRuntimeConfig, agent_id: str) -> bool:
        return host_activity.agent_in_turn(config, agent_id)

    def turn_ended_agents(self, config: McpRuntimeConfig, seen: dict[str, str]) -> list[str]:
        return host_activity.turn_ended_agents(config, seen)

    def new_stamped_ends(self, config: McpRuntimeConfig, seen: dict[str, str]) -> list[str]:
        return host_activity.new_stamped_ends(config, seen)

    # Usage.
    def usage_record_path(self, config: McpRuntimeConfig) -> Path | None:
        return provider_limits.provider_limits_path(config)

    def usage_read_batch(self, config: McpRuntimeConfig, seen: dict[str, str]) -> UsageReadBatch:
        return host_activity.usage_read_batch(config, seen)

    def read_usage(self, config: McpRuntimeConfig, batch: UsageReadBatch) -> object:
        return provider_limit_hold.read_usage_for_agents(config, batch)

    def suppress_limits_for_live_turn(self, config: McpRuntimeConfig, agent_id: str) -> None:
        provider_limits.suppress_provider_limits_for_live_tool_call(config, agent_id)

    # Child processes.
    def child_environment(self, base: Mapping[str, str]) -> dict[str, str]:
        return host_environment.host_environment(base)

    # Catalogue scope.
    def catalog_operation(self) -> AbstractContextManager[None]:
        return paseo_bridge.launcher_daemon_configuration()


def chat_address(
    settings: PaseoRuntimeSettings | None, server_id: str | None, agent_id: str | None
) -> tuple[str | None, str | None]:
    """The host's web route for one agent's chat, and why it cannot be given when it cannot.

    ``None`` names no configured host or no agent, which is the honest state rather than a
    guessed address: the embed list is what a browser may reach, and with no entry the host's
    web UI is not reachable from the dashboard at all.
    """

    if settings is None:
        return None, "no Paseo runtime is configured"
    if not agent_id:
        return None, "the start answer named no agent"
    if not server_id:
        return None, "the host did not name its server id"
    if not settings.embed:
        return None, "paseoRuntime.embed lists no dashboard origin, so no browser reaches the host"
    base = settings.embed[0].frame_base_url.rstrip("/")
    return f"{base}/h/{server_id}/agent/{agent_id}", None


def _send_payload(send: MessageSend) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "agentId": send.agent_id,
        "text": send.text,
        "messageId": send.message_id,
    }
    if send.images:
        payload["images"] = [
            {"data": image.data, "mimeType": image.mime_type} for image in send.images
        ]
    if send.attachments:
        payload["attachments"] = [
            {"type": "text", "mimeType": item.mime_type, "title": item.title, "text": item.text}
            for item in send.attachments
        ]
    if send.after_resume:
        payload["afterResume"] = True
    if send.turn_reported_by_host:
        payload["turnReportedByHost"] = True
    return payload


def _unanswered_send(error: paseo_bridge.PaseoBridgeFailure) -> MessageDelivery:
    uncertain = (
        _SEND_UNCERTAIN
        if error.code in {BRIDGE_TIMEOUT, SEND_OUTCOME_UNKNOWN}
        and "not known whether" not in str(error)
        else ""
    )
    return MessageDelivery(
        readable=False,
        refused="host-unreachable",
        detail=f"{error.code}: {error}{uncertain}",
        failure=error,
    )


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _message_delivery(value: object) -> MessageDelivery:
    if not isinstance(value, dict):
        return MessageDelivery(
            readable=False, refused="host-unreachable", detail=_UNREADABLE_DELIVERY
        )
    detail = value.get("detail")
    return MessageDelivery(
        readable=True,
        delivered=value.get("delivered") is True,
        taken=_text_or_none(value.get("taken")),
        turn_id=_text_or_none(value.get("turnId")),
        refused=_text_or_none(value.get("refused")),
        detail=str(detail) if detail else None,
        permission_pending=value.get("permissionPending") is True,
        permission=_text_or_none(value.get("permission")),
    )


def _turn_read(answer: object) -> TurnRead:
    if not isinstance(answer, dict):
        return TurnRead("unreadable")
    state = answer.get("state")
    reason = answer.get("reason")
    shown_reason = None if reason is None else str(reason)
    if state == "running":
        followed = answer.get("turnId")
        return TurnRead(
            "running", turn_id=followed if isinstance(followed, str) and followed else None
        )
    if state in ("undecided", "unavailable"):
        return TurnRead(state, reason=shown_reason)
    if state == "permission":
        permission = answer.get("permission")
        return TurnRead("permission", permission=str(permission) if permission else None)
    if state == "ended":
        error = answer.get("error")
        return TurnRead(
            "ended",
            outcome=_text_or_none(answer.get("outcome")),
            text=_text_or_none(answer.get("text")),
            text_truncated=answer.get("textTruncated") is True,
            error=str(error) if error else None,
            later_turn=answer.get("laterTurn") is True,
        )
    return TurnRead("unreadable")
