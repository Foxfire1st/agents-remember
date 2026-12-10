"""The cloud backend: one ephemeral host seat per independent slice, reached only through HostPort.

The seat is created idle in an empty scratch folder, then handed its prompt as a message; each
turn — the first one included — is followed through :meth:`HostPort.read_turn`, so no answer
passes through the host's truncated status text. It is reached exclusively through
:func:`host_port`; a host failure comes back as a structured result, never as a harness detail.

Tool isolation is honest about its reach. A seat is launched with no task server, with the
host's own denied-tool rules, and with the product's other-server rule, so a harness that reads
its own configuration cannot inherit the product's server registration. The launch call must
carry the exclusion record that says so, and a launch without one is refused
before the host is asked to create anything. What that buys is a fail-closed posture, not a
sandbox: an edit or a command the harness still asks permission for is caught by the permission
read, marks ``tool_calls_detected`` and fails the call closed; reads inside the scratch folder
are allowed; and the host does not report a turn's tool calls, so ``tool_calls_detected``
records the guard's state rather than a count.

The default is a fresh seat per independent ``slice_key``. A seat outlives its first turn only
for the retries of that same slice, or for a run that opted into ``reuse_session``; a reused seat
is kept only while the system prompt is unchanged and its estimated conversation would still
leave room for a reply, and every launch carries a fresh request identity so a later run can
never replay an earlier run's archived seat. Every seat the backend created is archived in
:meth:`HostSeatBackend.close`, on the failure paths, and by the context manager; a launch whose
answer was uncertain archives the id it minted, and the archive error never masks the failure
that reached it. The scratch folder belongs to the seat: it is removed whenever the seat retires
and created again for the next one, so a later slice never sees an earlier slice's files.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol

from agents_remember.application import agent_binding
from agents_remember.application.curation_pipeline.backends.host_seat_scratch import (
    create_scratch_root,
    remove_scratch,
    write_prompt_file,
)
from agents_remember.application.curation_pipeline.backends.host_seat_wait import (
    SeatObservation,
    SeatWatch,
    SentTurn,
    await_turn,
)
from agents_remember.application.curation_pipeline.backends.json_extract import (
    JsonExtraction,
    extract_json,
)
from agents_remember.application.curation_pipeline.backends.token_gate import (
    compute_verbatim_synth_cap,
    count_tokens,
)
from agents_remember.errors import (
    HostAuthorityRefusal,
    HostCallFailure,
    HostPortUnbound,
    HostRuntimeFailure,
    SeatRefusal,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.curation_pipeline import (
    HostSeatProfileConfig,
    LLMCallRequest,
    LLMCallResult,
)
from agents_remember.models.host.port import (
    AgentReading,
    MessageDelivery,
    MessageSend,
    SeatChoices,
    SeatCreationContext,
    SeatLaunch,
    TurnQuery,
    TurnRead,
    WorkspacePlacement,
    host_port,
)
from agents_remember.models.role_launch import LaunchOutcome

_LOGGER = logging.getLogger(__name__)
ROLE = "curator"
JSON_ONLY_NOTE = (
    "Answer with exactly one JSON value. Do not use tools, do not ask for permission, and do "
    "not edit files: the reply itself is the whole answer."
)
REPLY_RESERVE_TOKENS = 16_384
DEFAULT_SESSION_TOKEN_BUDGET = 160_000
#: The host failures a port call may raise; they cross as a structured result, never raw.
HOST_FAILURES = (
    HostCallFailure,
    HostRuntimeFailure,
    SeatRefusal,
    HostAuthorityRefusal,
    HostPortUnbound,
)


class _SeatFailure(Exception):
    """One seat exchange that ended the call; ``code`` is the result's error word."""

    def __init__(self, code: str, *, tool_calls_detected: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.tool_calls_detected = tool_calls_detected


class SeatHost(Protocol):
    """The host reads and writes this backend uses, as ``HostPort`` already states them.

    Stating the subset keeps a test double honest without reimplementing the whole host, and a
    bound ``HostPort`` satisfies it structurally — no adapter and no second host access path.
    """

    def host_denied_tools(self, config: McpRuntimeConfig, provider: str) -> tuple[str, ...]: ...

    def keeps_tool_copy_out(self, record: object) -> bool: ...

    def build_launch(self, launch: SeatLaunch) -> dict[str, Any]: ...

    def run_launch(
        self,
        config: McpRuntimeConfig,
        launch_call: Mapping[str, Any],
        *,
        before_create: Callable[[], bool],
        confirm: Callable[[McpRuntimeConfig, dict[str, Any], SeatCreationContext], LaunchOutcome],
    ) -> LaunchOutcome: ...

    def read_seat(self, config: McpRuntimeConfig, agent_id: str) -> AgentReading: ...

    def send_message(self, config: McpRuntimeConfig, send: MessageSend) -> MessageDelivery: ...

    def read_turn(self, config: McpRuntimeConfig, query: TurnQuery) -> TurnRead: ...

    def archive_seat(self, config: McpRuntimeConfig, agent_id: str) -> object: ...


@dataclass(frozen=True, slots=True)
class HostSeatOptions:
    """Everything the backend takes beside its runtime config and profile."""

    host: SeatHost | None = None
    scratch_parent: Path | None = None
    forbidden_roots: tuple[Path, ...] = field(default_factory=tuple)
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    poll_seconds: float = 0.0


class HostSeatBackend:
    """A curated-pipeline backend served by ephemeral host seats."""

    def __init__(
        self,
        config: McpRuntimeConfig,
        profile: HostSeatProfileConfig,
        options: HostSeatOptions | None = None,
    ) -> None:
        chosen = options or HostSeatOptions()
        self._config = config
        self._profile = profile
        self._bound_host = chosen.host
        self._scratch_parent = chosen.scratch_parent
        self._forbidden_roots = chosen.forbidden_roots
        self._sleep = chosen.sleep
        self._clock = chosen.clock
        self._poll_seconds = chosen.poll_seconds
        self._agent_id: str | None = None
        self._seat_slice: str | None = None
        self._seat_system_prompt: str | None = None
        self._seat_turns = 0
        self._session_tokens = 0
        self._scratch: Path | None = None

    def complete_json(self, request: LLMCallRequest) -> LLMCallResult:
        started = self._clock()
        retries = 0
        try:
            agent_id = self._seat_for(request)
            text = self._exchange(request, agent_id)
            while True:
                extraction = self._extraction(request, text)
                if extraction.valid or retries >= request.max_json_retries:
                    if not extraction.valid:
                        # An exhausted parse leaves a seat whose conversation is a failed
                        # answer; the next call starts clean instead of inheriting it.
                        self._retire_seat()
                    return self._answer(started, text, extraction, retries)
                retries += 1
                text = self._send_repair(agent_id, request, retries, extraction.error_detail)
        except _SeatFailure as failure:
            self._retire_seat()
            return self._failure(
                started,
                failure.code,
                retries,
                tool_calls_detected=failure.tool_calls_detected,
            )
        except HOST_FAILURES as error:
            self._retire_seat()
            return self._failure(started, _host_error_code(error), retries)
        except BaseException:
            # A cancelled turn or a broken instrument must not leave the seat running.
            self._retire_seat()
            raise

    def verbatim_synth_cap(self, max_tokens: int) -> int:
        return compute_verbatim_synth_cap(
            self._profile.max_context,
            max_tokens,
            overhead_tokens=self._profile.harness_overhead_tokens,
        )

    def close(self) -> None:
        self._retire_seat()

    def __enter__(self) -> HostSeatBackend:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def _seat_for(self, request: LLMCallRequest) -> str:
        """The seat for this call: created idle here, and its prompt sent by the first exchange."""
        if self._agent_id is not None and not self._keeps_seat(request):
            self._retire_seat()
        if self._agent_id is None:
            self._agent_id = self._launch(request)
            self._seat_slice = request.slice_key
            self._seat_system_prompt = request.system_prompt
            self._seat_turns = 0
            self._session_tokens = 0
        return self._agent_id

    def _keeps_seat(self, request: LLMCallRequest) -> bool:
        if self._seat_system_prompt != request.system_prompt:
            return False
        same_slice = self._seat_slice == request.slice_key
        if not (same_slice or self._profile.reuse_session):
            return False
        return not self._context_exhausted()

    def _context_exhausted(self) -> bool:
        budget = DEFAULT_SESSION_TOKEN_BUDGET
        if self._profile.max_context is not None:
            budget = max(
                1,
                self._profile.max_context
                - self._profile.harness_overhead_tokens
                - REPLY_RESERVE_TOKENS,
            )
        return self._session_tokens >= budget

    def _launch(self, request: LLMCallRequest) -> str:
        host = self._host()
        # A fresh identity for every launch: a call id restarts per run, so an idempotency key
        # derived from it would let a second run replay the first run's archived seat.
        agent_id = str(uuid.uuid4())
        launch = SeatLaunch(
            agent_id=agent_id,
            request_id=str(uuid.uuid4()),
            role=ROLE,
            provider=self._profile.harness,
            title=f"curated pipeline {request.phase}",
            labels={"ar-curation-pipeline": request.phase},
            recovery_note=f"{request.system_prompt}\n\n{JSON_ONLY_NOTE}",
            prompt=None,
            tool_server=None,
            placement=WorkspacePlacement(folder=str(self._scratch_dir())),
            choices=SeatChoices(model=self._profile.model, effort=self._profile.effort),
            host_denied_tools=_denied_tools(host, self._config, self._profile.harness),
        )
        call = host.build_launch(launch)
        self._require_exclusion_cleared(host, call)
        try:
            outcome = host.run_launch(
                self._config,
                call,
                before_create=_admit,
                confirm=_create_seat,
            )
        except BaseException:
            # The host may have created the agent before it failed; its id is ours alone.
            self._archive(agent_id)
            raise
        if outcome.kind != "created":
            self._archive(agent_id)
            if outcome.lost_agent_id is not None:
                self._archive(outcome.lost_agent_id)
            raise _SeatFailure(_outcome_code(outcome))
        return agent_id

    @staticmethod
    def _require_exclusion_cleared(host: SeatHost, launch_call: dict[str, Any]) -> None:
        """Refuse a launch that does not carry a record keeping the tool copy out.

        A seat whose launch states denied rules must carry the record that says the harness was
        handed them; a launch without one fails closed here, before the host creates anything.
        """
        record = launch_call.get("serverExclusion")
        if record is None or not host.keeps_tool_copy_out(record):
            raise _SeatFailure("tool_copy_not_excluded")

    def _prompt_message(self, request: LLMCallRequest) -> str:
        prompt = request.user_prompt
        if request.shared_prefix:
            prompt = f"{request.shared_prefix}\n\n{prompt}"
        limit = self._profile.max_message_chars
        if limit is None or len(prompt) <= limit:
            return prompt
        path = write_prompt_file(self._scratch_dir(), request.call_id, prompt)
        _LOGGER.info("scratch-file prompt handoff for %s (%d chars)", request.call_id, len(prompt))
        return (
            f"The prompt for this call is the file {path}. Read ONLY that one file, use no other "
            f"tools and edit no files, then answer with one JSON value."
        )

    def _exchange(self, request: LLMCallRequest, agent_id: str) -> str:
        """Send one turn's prompt and follow its answer; every turn uses the same pairing."""
        send = MessageSend(
            agent_id=agent_id,
            message_id=f"{request.call_id}-turn-{self._next_turn()}",
            text=self._prompt_message(request),
        )
        return self._await_turn(request, send, self._send(send))

    def _send_repair(
        self, agent_id: str, request: LLMCallRequest, attempt: int, detail: str | None
    ) -> str:
        send = MessageSend(
            agent_id=agent_id,
            message_id=f"{request.call_id}-retry-{attempt}-turn-{self._next_turn()}",
            text=_repair_text(detail),
        )
        return self._await_turn(request, send, self._send(send))

    def _await_turn(
        self, request: LLMCallRequest, send: MessageSend, delivery: MessageDelivery
    ) -> str:
        turn = SentTurn(agent_id=send.agent_id, send=send, delivery=delivery)
        observation = await_turn(self._host(), self._config, turn, self._watch())
        return self._settle(observation, send.agent_id, request)

    def _settle(self, observation: SeatObservation, agent_id: str, request: LLMCallRequest) -> str:
        if observation.permission_refused:
            _LOGGER.warning("seat %s asked for permission; failing the call closed", agent_id)
            self._retire_seat()
            raise _SeatFailure("permission_refused", tool_calls_detected=True)
        if observation.error is not None:
            raise _SeatFailure(observation.error)
        text = observation.text or ""
        self._session_tokens += count_tokens(
            request.system_prompt + request.shared_prefix + request.user_prompt
        ) + count_tokens(text)
        return text

    def _next_turn(self) -> int:
        self._seat_turns += 1
        return self._seat_turns

    def _watch(self) -> SeatWatch:
        return SeatWatch(
            deadline_seconds=self._profile.timeout_seconds,
            clock=self._clock,
            sleep=self._sleep,
            poll_seconds=self._poll_seconds,
        )

    def _send(self, send: MessageSend) -> MessageDelivery:
        delivery = self._host().send_message(self._config, send)
        if delivery.delivered:
            return delivery
        if delivery.permission_pending:
            self._retire_seat()
            raise _SeatFailure("permission_refused", tool_calls_detected=True)
        raise _SeatFailure(f"message_not_delivered:{delivery.refused or 'unknown'}")

    def _extraction(self, request: LLMCallRequest, text: str) -> JsonExtraction:
        if not request.expect_json:
            return JsonExtraction(valid=True)
        return extract_json(text)

    def _answer(
        self, started: float, text: str, extraction: JsonExtraction, retries: int
    ) -> LLMCallResult:
        return LLMCallResult(
            ok=extraction.valid,
            raw_text=text,
            parsed_json=extraction.value,
            json_valid=extraction.valid,
            json_preparse_used=extraction.preparse_used,
            json_preparse_reason=extraction.preparse_reason,
            json_error_detail=extraction.error_detail,
            finish_reason="stop",
            elapsed_seconds=self._clock() - started,
            error=None if extraction.valid else "json_invalid",
            retries_used=retries,
        )

    def _failure(
        self,
        started: float,
        code: str,
        retries: int,
        *,
        tool_calls_detected: bool = False,
    ) -> LLMCallResult:
        return LLMCallResult(
            ok=False,
            finish_reason="permission_refused" if code == "permission_refused" else None,
            elapsed_seconds=self._clock() - started,
            tool_calls_detected=tool_calls_detected,
            error=code,
            retries_used=retries,
        )

    def _host(self) -> SeatHost:
        if self._bound_host is None:
            self._bound_host = host_port()
        return self._bound_host

    def _scratch_dir(self) -> Path:
        if self._scratch is None:
            self._scratch = create_scratch_root(
                parent=self._scratch_parent, forbidden_roots=self._forbidden_roots
            )
        return self._scratch

    def _retire_seat(self) -> None:
        agent_id, self._agent_id = self._agent_id, None
        self._seat_slice = None
        self._seat_system_prompt = None
        self._seat_turns = 0
        self._session_tokens = 0
        scratch, self._scratch = self._scratch, None
        if scratch is not None:
            remove_scratch(scratch)
        if agent_id is not None:
            self._archive(agent_id)

    def _archive(self, agent_id: str) -> None:
        try:
            self._host().archive_seat(self._config, agent_id)
        except Exception as error:  # cleanup must never mask the failure that reached it
            _LOGGER.warning("archive_seat failed for seat %s: %s", agent_id, error)


def _denied_tools(host: SeatHost, config: McpRuntimeConfig, harness: str) -> tuple[str, ...]:
    """The host's own denied-tool rules plus the product's other-server rule, deduplicated.

    A harness that reads its own configuration also reads the registrations beside the launch;
    naming the product's server keeps that copy out of a seat whose launch carries no task
    server at all. The rule is the product's own rule, never a copy of it.
    """
    rules = [*host.host_denied_tools(config, harness), agent_binding.other_product_rule()]
    return tuple(dict.fromkeys(rules))


def _admit() -> bool:
    """The launch's admission: a curated seat has no closing leaf to wait for."""
    return True


def _create_seat(
    _config: McpRuntimeConfig, call: dict[str, Any], context: SeatCreationContext
) -> LaunchOutcome:
    """The launch continuation: create the idle seat, as the call states it."""
    return context.seats.create(call)


def _outcome_code(outcome: LaunchOutcome) -> str:
    return f"launch_{outcome.code or outcome.kind}"


def _host_error_code(error: object) -> str:
    code = getattr(error, "code", None) or getattr(error, "reason", None)
    return f"host_failure:{code or type(error).__name__}"


def _repair_text(detail: str | None) -> str:
    return (
        "Your previous reply was not valid JSON. Answer with exactly one JSON value: no prose and "
        f"no code fences. The parser reported: {detail or 'no diagnostic'}"
    )
