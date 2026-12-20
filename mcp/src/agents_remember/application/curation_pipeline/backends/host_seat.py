"""The cloud backend: ephemeral host seats reached exclusively through HostPort.

Each seat is created idle in the single reusable per-user scratch folder, then handed its prompt
as a message; every turn — the first one included — is followed through :meth:`HostPort.read_turn`,
so no answer passes through the host's truncated status text. Tool isolation requires an exclusion
record keeping the product tool copy out and fails closed on any permission prompt.

When ``reuse_session`` is enabled (the default), one seat serves a leaf across turns while
avoiding both prefix duplication and silent harness compaction:

- ``shared_prefix`` is sent only on Turn 1 of a seat (or when its content hash changes) and
  omitted on Turns 2..N of the same seat.
- ``_retained_tokens`` tracks the live conversation window estimate (counting ``system_prompt``
  once on Turn 1, ``shared_prefix`` once when sent, plus each turn's user message and reply);
  ``_billed_tokens`` tracks cumulative billed input+output tokens for telemetry.
- Before every turn, a predictive rotation check retires the seat if
  ``_retained_tokens + next_turn_est >= rotate_threshold`` (keeping ``COMPACTION_SAFETY_MARGIN_TOKENS``
  clear below ``max_context - harness_overhead_tokens - output_reserve``), so the next turn starts
  fresh and automatically re-sends ``shared_prefix``.
- If a reused seat fails mid-leaf on a real ``TurnRead`` / ``HostPort`` loss signal (unavailable,
  unreadable, ended without reply, later turn, refused send, or closed session), the backend
  retires it cleanly and performs at most one fresh-seat rotation retry with ``shared_prefix``.
"""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, Final, Protocol

from agents_remember.application import agent_binding
from agents_remember.application.curation_pipeline.backends.host_seat_scratch import (
    ensure_scratch_root,
    remove_prompt_files,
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
    check_request_budget,
    compute_prompt_budget,
    count_tokens,
    profile_fingerprint_with_digest,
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
ROLE: Final[str] = "curator"
JSON_ONLY_NOTE: Final[str] = (
    "Answer with exactly one JSON value. Do not use tools, do not ask for permission, and do "
    "not edit files: the reply itself is the whole answer."
)
#: Safety margin kept clear below harness auto-compaction trigger for proactive pre-turn rotation.
COMPACTION_SAFETY_MARGIN_TOKENS: Final[int] = 24_576
#: The host failures a port call may raise; they cross as a structured result, never raw.
HOST_FAILURES = (
    HostCallFailure,
    HostRuntimeFailure,
    SeatRefusal,
    HostAuthorityRefusal,
    HostPortUnbound,
)
_MID_LEAF_LOSS_PREFIXES: Final[tuple[str, ...]] = (
    "turn_unavailable:",
    "turn_unreadable:",
    "turn_later_turn:",
    "message_not_delivered:",
    "seat_unreachable:",
    "seat_error:",
)
_MID_LEAF_LOSS_CODES: Final[frozenset[str]] = frozenset(
    {
        "seat_turn_ended_without_reply",
        "seat_session_closed",
        "seat_archived",
        "seat_not_found",
    }
)


class _SeatFailure(Exception):
    """One seat exchange that ended the call; ``code`` is the result's error word."""

    def __init__(self, code: str, *, tool_calls_detected: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.tool_calls_detected = tool_calls_detected


class SeatHost(Protocol):
    """The host reads and writes this backend uses, as ``HostPort`` already states them."""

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
    on_seat_change: Callable[[str, str], None] | None = None
    on_event: Callable[[dict[str, Any]], None] | None = None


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
        self._on_seat_change = chosen.on_seat_change
        self._on_event = chosen.on_event
        self._agent_id: str | None = None
        self._seat_slice: str | None = None
        self._seat_system_prompt: str | None = None
        self._seat_turns = 0
        self._retained_tokens = 0
        self._peak_retained_tokens = 0
        self._billed_tokens = 0
        self._sent_shared_prefix_hash: str | None = None
        self._seat_rotations = 0
        self._scratch: Path | None = None
        self._seat_token: str = uuid.uuid4().hex[:12]
        self._written_prompt_files: list[Path] = []
        self._owed_seats: set[str] = set()
        self._uncertain_seats: set[str] = set()
        # Fail closed at construction if max_context / overhead / max_tokens leave < 8,192 tokens.
        self.prompt_budget()

    @property
    def owed_seat_ids(self) -> tuple[str, ...]:
        """Inner seat IDs still owed archival confirmation (including unresolved creations)."""
        return tuple(sorted(self._owed_seats))

    @property
    def uncertain_seat_ids(self) -> tuple[str, ...]:
        """Inner seat IDs whose creation outcome remained unresolved."""
        return tuple(sorted(self._uncertain_seats))

    @property
    def default_max_tokens(self) -> int:
        return self._profile.effective_max_tokens

    @property
    def max_items_per_batch(self) -> int:
        return self._profile.effective_max_items_per_batch

    @property
    def retained_tokens(self) -> int:
        return self._retained_tokens

    @property
    def peak_retained_tokens(self) -> int:
        return self._peak_retained_tokens

    @property
    def billed_tokens(self) -> int:
        return self._billed_tokens

    @property
    def seat_rotations(self) -> int:
        return self._seat_rotations

    def session_telemetry(self) -> dict[str, int]:
        return {
            "retainedTokens": self._retained_tokens,
            "peakRetainedTokens": self._peak_retained_tokens,
            "billedTokens": self._billed_tokens,
            "seatRotations": self._seat_rotations,
        }

    def prompt_budget(self, reserve_output_tokens: int | None = None) -> int:
        output_reserve = (
            reserve_output_tokens
            if reserve_output_tokens is not None
            else self._profile.effective_max_tokens
        )
        return compute_prompt_budget(
            self._profile.max_context,
            output_reserve,
            overhead_tokens=self._profile.harness_overhead_tokens,
        )

    def profile_fingerprint(self) -> dict[str, Any]:
        return profile_fingerprint_with_digest(
            {
                "kind": self._profile.kind,
                "harness": self._profile.harness,
                "model": self._profile.model,
                "effort": self._profile.effort,
                "maxContext": self._profile.max_context,
                "maxTokens": self._profile.effective_max_tokens,
                "maxItemsPerBatch": self.max_items_per_batch,
                "reuseSession": self._profile.reuse_session,
                "harnessOverheadTokens": self._profile.harness_overhead_tokens,
                "maxMessageChars": self._profile.max_message_chars,
            }
        )

    def complete_json(self, request: LLMCallRequest) -> LLMCallResult:
        started = self._clock()
        budget_check = check_request_budget(
            request,
            budget=self.prompt_budget(request.max_tokens),
            fingerprint=self.profile_fingerprint(),
        )
        if isinstance(budget_check, str):
            return LLMCallResult(
                ok=False,
                elapsed_seconds=self._clock() - started,
                error=budget_check,
                retries_used=0,
            )
        rotation_retries = 0
        while True:
            retries = 0
            was_reused = False
            try:
                agent_id, was_reused = self._seat_for(request)
                text = self._exchange(request, agent_id)
                while True:
                    extraction = self._extraction(request, text)
                    if extraction.valid or retries >= request.max_json_retries:
                        if not extraction.valid:
                            self._retire_seat()
                        return self._answer(started, text, extraction, retries)
                    retries += 1
                    text = self._send_repair(agent_id, request, retries, extraction.error_detail)
            except _SeatFailure as failure:
                self._retire_seat()
                if (
                    was_reused
                    and rotation_retries < 1
                    and _is_recoverable_mid_leaf_loss(failure.code)
                ):
                    rotation_retries += 1
                    self._seat_rotations += 1
                    self._emit_seat_rotation("mid_leaf_loss", failure.code)
                    continue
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
                self._retire_seat()
                raise

    def close(self) -> None:
        self._retire_seat()
        for seat_id in tuple(self._owed_seats):
            self._archive(seat_id, uncertain=seat_id in self._uncertain_seats)

    def __enter__(self) -> HostSeatBackend:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def _seat_for(self, request: LLMCallRequest) -> tuple[str, bool]:
        """Return ``(agent_id, was_reused)``, rotating proactively before compaction margin."""
        if self._agent_id is not None and not self._keeps_seat(request):
            self._seat_rotations += 1
            self._emit_seat_rotation("compaction_margin", request.slice_key)
            self._retire_seat()
        if self._agent_id is None:
            self._agent_id = self._launch(request)
            self._seat_slice = request.slice_key
            self._seat_system_prompt = request.system_prompt
            self._seat_turns = 0
            self._retained_tokens = 0
            self._sent_shared_prefix_hash = None
            return self._agent_id, False
        return self._agent_id, self._seat_turns >= 1

    def _keeps_seat(self, request: LLMCallRequest) -> bool:
        if self._seat_system_prompt != request.system_prompt:
            return False
        same_slice = self._seat_slice == request.slice_key
        if not (same_slice or self._profile.reuse_session):
            return False
        return not self._would_hit_rotation_threshold(request)

    def _rotate_threshold(self, output_reserve: int) -> int:
        return (
            self._profile.max_context
            - self._profile.harness_overhead_tokens
            - output_reserve
            - COMPACTION_SAFETY_MARGIN_TOKENS
        )

    def _would_hit_rotation_threshold(self, request: LLMCallRequest) -> bool:
        output_reserve = (
            request.max_tokens
            if request.max_tokens is not None
            else self._profile.effective_max_tokens
        )
        prefix_hash = _prefix_hash(request.shared_prefix)
        will_send_prefix = bool(request.shared_prefix) and (
            self._seat_turns == 0 or self._sent_shared_prefix_hash != prefix_hash
        )
        sent_tokens = count_tokens(request.user_prompt) + (
            count_tokens(request.shared_prefix) if will_send_prefix else 0
        )
        next_turn_est = sent_tokens
        return self._retained_tokens + next_turn_est >= self._rotate_threshold(output_reserve)

    def _launch(self, request: LLMCallRequest) -> str:
        host = self._host()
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
        self._owed_seats.add(agent_id)
        self._uncertain_seats.add(agent_id)
        self._notify_seat_change("minted", agent_id)
        entered_create = False

        def _track_admit() -> bool:
            nonlocal entered_create
            entered_create = True
            return _admit()

        try:
            outcome = host.run_launch(
                self._config,
                call,
                before_create=_track_admit,
                confirm=_create_seat,
            )
        except BaseException:
            if not entered_create:
                self._uncertain_seats.discard(agent_id)
                self._owed_seats.discard(agent_id)
                self._notify_seat_change("archived", agent_id)
            else:
                self._notify_seat_change("uncertain", agent_id)
                self._archive(agent_id, uncertain=True)
            raise
        if outcome.kind != "created":
            if not entered_create and outcome.lost_agent_id is None:
                self._uncertain_seats.discard(agent_id)
                self._owed_seats.discard(agent_id)
                self._notify_seat_change("archived", agent_id)
                raise _SeatFailure(_outcome_code(outcome))
            uncertain = outcome.kind not in {"refused"}
            if uncertain:
                self._notify_seat_change("uncertain", agent_id)
            else:
                self._uncertain_seats.discard(agent_id)
            self._archive(agent_id, uncertain=uncertain)
            if outcome.lost_agent_id is not None:
                self._owed_seats.add(outcome.lost_agent_id)
                self._uncertain_seats.add(outcome.lost_agent_id)
                self._notify_seat_change("lost", outcome.lost_agent_id)
                self._archive(outcome.lost_agent_id, uncertain=True)
            raise _SeatFailure(_outcome_code(outcome))
        self._uncertain_seats.discard(agent_id)
        self._notify_seat_change("created", agent_id)
        return agent_id

    @staticmethod
    def _require_exclusion_cleared(host: SeatHost, launch_call: dict[str, Any]) -> None:
        record = launch_call.get("serverExclusion")
        if record is None or not host.keeps_tool_copy_out(record):
            raise _SeatFailure("tool_copy_not_excluded")

    def _prompt_message(self, request: LLMCallRequest) -> tuple[str, bool, str | None]:
        prefix_hash = _prefix_hash(request.shared_prefix)
        send_prefix = bool(request.shared_prefix) and (
            self._seat_turns == 0 or self._sent_shared_prefix_hash != prefix_hash
        )
        if send_prefix:
            prompt = f"{request.shared_prefix}\n\n{request.user_prompt}"
        elif request.shared_prefix:
            prompt = f"Use the LEAF SHARED CONTEXT provided in Turn 1.\n\n{request.user_prompt}"
        else:
            prompt = request.user_prompt
        limit = self._profile.max_message_chars
        if limit is None or len(prompt) <= limit:
            return prompt, send_prefix, prefix_hash
        token = f"{self._seat_token}-t{self._seat_turns + 1}"
        path = write_prompt_file(self._scratch_dir(), token, request.call_id, prompt)
        self._written_prompt_files.append(path)
        _LOGGER.info("scratch-file prompt handoff for %s (%d chars)", request.call_id, len(prompt))
        handoff_text = (
            f"The prompt for this call is the file {path}. Read ONLY that one file, use no other "
            f"tools and edit no files, then answer with one JSON value."
        )
        return handoff_text, send_prefix, prefix_hash

    def _exchange(self, request: LLMCallRequest, agent_id: str) -> str:
        """Send one turn's prompt and follow its answer; every turn uses the same pairing."""
        message_text, send_prefix, prefix_hash = self._prompt_message(request)
        turn_num = self._next_turn()
        send = MessageSend(
            agent_id=agent_id,
            message_id=f"{request.call_id}-turn-{turn_num}",
            text=message_text,
        )
        added_input = (
            (count_tokens(request.system_prompt) if turn_num == 1 else 0)
            + (count_tokens(request.shared_prefix) if send_prefix else 0)
            + count_tokens(request.user_prompt)
        )
        text = self._await_turn(send, self._send(send), added_input=added_input)
        if send_prefix:
            self._sent_shared_prefix_hash = prefix_hash
        return text

    def _send_repair(
        self, agent_id: str, request: LLMCallRequest, attempt: int, detail: str | None
    ) -> str:
        repair = _repair_text(detail)
        turn_num = self._next_turn()
        send = MessageSend(
            agent_id=agent_id,
            message_id=f"{request.call_id}-retry-{attempt}-turn-{turn_num}",
            text=repair,
        )
        return self._await_turn(send, self._send(send), added_input=count_tokens(repair))

    def _await_turn(self, send: MessageSend, delivery: MessageDelivery, *, added_input: int) -> str:
        turn = SentTurn(agent_id=send.agent_id, send=send, delivery=delivery)
        observation = await_turn(self._host(), self._config, turn, self._watch())
        return self._settle(observation, send.agent_id, added_input=added_input)

    def _settle(self, observation: SeatObservation, agent_id: str, *, added_input: int) -> str:
        if observation.permission_refused:
            _LOGGER.warning("seat %s asked for permission; failing the call closed", agent_id)
            self._retire_seat()
            raise _SeatFailure("permission_refused", tool_calls_detected=True)
        if observation.error is not None:
            raise _SeatFailure(observation.error)
        text = observation.text or ""
        reply_tokens = count_tokens(text)
        self._retained_tokens += added_input + reply_tokens
        self._peak_retained_tokens = max(self._peak_retained_tokens, self._retained_tokens)
        self._billed_tokens += self._retained_tokens + self._profile.harness_overhead_tokens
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
            self._scratch = ensure_scratch_root(
                parent=self._scratch_parent, forbidden_roots=self._forbidden_roots
            )
        return self._scratch

    def _retire_seat(self) -> None:
        agent_id, self._agent_id = self._agent_id, None
        self._seat_slice = None
        self._seat_system_prompt = None
        self._seat_turns = 0
        self._retained_tokens = 0
        self._sent_shared_prefix_hash = None
        self._scratch = None
        self._seat_token = uuid.uuid4().hex[:12]
        written, self._written_prompt_files = self._written_prompt_files, []
        if written:
            remove_prompt_files(written)
        if agent_id is not None:
            self._archive(agent_id)

    def _notify_seat_change(self, event: str, agent_id: str) -> None:
        if self._on_seat_change is not None:
            self._on_seat_change(event, agent_id)

    def set_event_callback(self, callback: Callable[[dict[str, Any]], None] | None) -> None:
        self._on_event = callback

    def _emit_seat_rotation(self, reason: str, detail: str) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(
                {
                    "kind": "seat_rotated",
                    "reason": reason,
                    "detail": detail,
                    "seatRotations": self._seat_rotations,
                    "retainedTokens": self._retained_tokens,
                    "billedTokens": self._billed_tokens,
                }
            )
        except Exception:
            return

    def _archive(self, agent_id: str, *, uncertain: bool = False) -> None:
        try:
            reply = self._host().archive_seat(self._config, agent_id)
        except Exception as error:  # cleanup must never mask the failure that reached it
            _LOGGER.warning("archive_seat failed for seat %s: %s", agent_id, error)
            return
        # A host absence while creation is still unresolved never clears owed debt.
        archived = getattr(reply, "archived", None)
        found = getattr(reply, "found", None)
        cleared = archived is True or (found is False and not uncertain)
        if cleared:
            self._owed_seats.discard(agent_id)
            self._uncertain_seats.discard(agent_id)
            self._notify_seat_change("archived", agent_id)


def _prefix_hash(shared_prefix: str) -> str | None:
    if not shared_prefix:
        return None
    return hashlib.sha256(shared_prefix.encode("utf-8")).hexdigest()


def _is_recoverable_mid_leaf_loss(code: str) -> bool:
    return code in _MID_LEAF_LOSS_CODES or code.startswith(_MID_LEAF_LOSS_PREFIXES)


def _denied_tools(host: SeatHost, config: McpRuntimeConfig, harness: str) -> tuple[str, ...]:
    rules = [*host.host_denied_tools(config, harness), agent_binding.other_product_rule()]
    return tuple(dict.fromkeys(rules))


def _admit() -> bool:
    return True


def _create_seat(
    _config: McpRuntimeConfig, call: dict[str, Any], context: SeatCreationContext
) -> LaunchOutcome:
    return context.seats.create(call)


def _outcome_code(outcome: LaunchOutcome) -> str:
    return f"launch_{outcome.code or outcome.kind}"


def _host_error_code(error: object) -> str:
    code = getattr(error, "code", None) or getattr(error, "reason", None)
    return f"host_failure:{code or type(error).__name__}"


def _repair_text(detail: str | None) -> str:
    return (
        "Your previous reply was not valid JSON. Re-emit the ENTIRE complete JSON object formatted "
        "as 2-space indented multi-line JSON (do NOT minify onto one line), with no prose and no "
        f"code fences. The parser reported: {detail or 'no diagnostic'}"
    )
