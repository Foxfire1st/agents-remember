"""Hermetic checks of the curated-pipeline backends: parse, cap, HTTP plugin and host seat."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

MCP_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(MCP_SRC))

from agents_remember.application.agent_binding import (
    CLAUDE_OTHER_SERVER_RULE,
    EXCLUSION_MODE_CLAUDE,
    exclusion_keeps_copy_out,
)
from agents_remember.application.curation_pipeline.backends import (
    factory,
    host_seat_scratch,
    token_gate,
)
from agents_remember.application.curation_pipeline.backends.host_seat import (
    JSON_ONLY_NOTE,
    HostSeatBackend,
    HostSeatOptions,
    SeatHost,
)
from agents_remember.application.curation_pipeline.backends.host_seat_scratch import (
    SCRATCH_FOLDER_NAME,
    STALE_PROMPT_MAX_AGE_SECONDS,
    ensure_scratch_root,
    write_prompt_file,
)
from agents_remember.application.curation_pipeline.backends.json_extract import extract_json
from agents_remember.application.curation_pipeline.backends.openai_compat import (
    OpenAICompatBackend,
)
from agents_remember.application.curation_pipeline.backends.token_gate import (
    PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS,
    compute_prompt_budget,
    count_tokens,
)
from agents_remember.cli.paseo_host import PaseoHost
from agents_remember.cli.paseo_launch import build_launch_call
from agents_remember.errors import CurationBackendError, HostCallFailure
from agents_remember.kernel.agentic_settings import (
    AgenticSettings,
    CuratorProfileSettings,
    KernelCuratorPipelineSettings,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.curation_pipeline import (
    HostSeatProfileConfig,
    LLMCallRequest,
    OpenAICompatProfileConfig,
)
from agents_remember.models.host.port import (
    AgentReading,
    MessageDelivery,
    SeatArchiveReply,
    SeatChoices,
    SeatCreation,
    SeatCreationContext,
    SeatLaunch,
    TurnQuery,
    TurnRead,
    WorkspacePlacement,
)
from agents_remember.models.role_launch import LaunchExecutionPolicy, LaunchOutcome


def _config(tmp_path: Path) -> McpRuntimeConfig:
    return McpRuntimeConfig(
        config_path=tmp_path / "config.json",
        coordination_root=tmp_path / "coordination",
        workspace_root=tmp_path / "workspace",
        transcript_root=tmp_path / "transcripts",
    )


def _request(
    call_id: str = "call-1",
    slice_key: str = "slice-a",
    shared_prefix: str = "",
    max_tokens: int | None = None,
    max_json_retries: int = 2,
) -> LLMCallRequest:
    return LLMCallRequest(
        phase="chunk",
        call_id=call_id,
        slice_key=slice_key,
        system_prompt="You curate one chunk.",
        user_prompt="Chunk: alpha",
        shared_prefix=shared_prefix,
        max_tokens=max_tokens,
        max_json_retries=max_json_retries,
    )


def _ended(text: str) -> TurnRead:
    return TurnRead(state="ended", text=text)


class _Seats:
    def __init__(self, host: FakeHost) -> None:
        self._host = host

    def create(self, call: Mapping[str, Any]) -> LaunchOutcome:
        self._host.created.append(dict(call))
        return LaunchOutcome(kind="created")


class FakeHost:
    """The host port as the backend sees it: real launch calls, scripted turns, archived seats."""

    def __init__(
        self, turns: list[TurnRead] | None = None, reading: AgentReading | None = None
    ) -> None:
        self.turns = turns or []
        self.reading = reading
        self.queries: list[TurnQuery] = []
        self.launches: list[SeatLaunch] = []
        self.created: list[dict[str, Any]] = []
        self.run_calls: list[dict[str, Any]] = []
        self.sent: list[Any] = []
        self.archived: list[str] = []
        self.seat_reads = 0
        self.launch_outcome: LaunchOutcome | None = None
        self.launch_failure: BaseException | None = None
        self.send_failure: BaseException | None = None
        self.turn_failure: BaseException | None = None

    def host_denied_tools(self, _config: McpRuntimeConfig, _provider: str) -> tuple[str, ...]:
        return ("Bash",)

    def keeps_tool_copy_out(self, record: object) -> bool:
        return exclusion_keeps_copy_out(record)

    def build_launch(self, launch: SeatLaunch) -> dict[str, Any]:
        self.launches.append(launch)
        return build_launch_call(launch)

    def run_launch(
        self,
        config: McpRuntimeConfig,
        call: Mapping[str, Any],
        *,
        before_create,
        confirm,
        execution: LaunchExecutionPolicy | None = None,
    ) -> LaunchOutcome:
        assert before_create() is True
        self.run_calls.append(dict(call))
        if self.launch_failure is not None:
            raise self.launch_failure
        if self.launch_outcome is not None:
            return self.launch_outcome
        context = SeatCreationContext(
            seats=cast(SeatCreation, _Seats(self)),
            predecessor_settled=True,
            workspace_preparation=None,
            execution=execution or LaunchExecutionPolicy(),
        )
        return confirm(config, dict(call), context)

    def read_seat(self, _config: McpRuntimeConfig, _agent_id: str) -> AgentReading:
        self.seat_reads += 1
        assert self.reading is not None, "a seat read must only classify an unavailable turn"
        return self.reading

    def read_turn(self, _config: McpRuntimeConfig, query: TurnQuery) -> TurnRead:
        self.queries.append(query)
        if self.turn_failure is not None:
            raise self.turn_failure
        if not self.turns:
            return _ended('{"a": 1}')
        if len(self.turns) > 1:
            return self.turns.pop(0)
        return self.turns[0]

    def send_message(self, _config: McpRuntimeConfig, send: Any) -> MessageDelivery:
        self.sent.append(send)
        if self.send_failure is not None:
            raise self.send_failure
        return MessageDelivery(
            readable=True, delivered=True, taken="started", turn_id=f"turn-{len(self.sent)}"
        )

    def archive_seat(
        self, _config: McpRuntimeConfig, agent_id: str, _timeout_seconds=None
    ) -> SeatArchiveReply:
        self.archived.append(agent_id)
        return SeatArchiveReply(agent_id, True, True, False, None, "archived")


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _seat_backend(
    tmp_path: Path,
    host: FakeHost,
    *,
    profile: HostSeatProfileConfig | None = None,
    scratch_parent: Path | None = None,
) -> HostSeatBackend:
    return HostSeatBackend(
        _config(tmp_path),
        profile
        or HostSeatProfileConfig(
            harness="claude",
            max_context=200_000,
            timeout_seconds=1.0,  # load-independent: fake host clock drives the deadline
        ),
        HostSeatOptions(
            host=cast(SeatHost, host),
            scratch_parent=scratch_parent or tmp_path / "scratch",
            sleep=lambda seconds: None,
            clock=_Clock(),
            poll_seconds=0.0,
        ),
    )


class TestJsonExtract:
    def test_strict_json_is_never_rewritten_and_think_inside_a_string_survives(self) -> None:
        payload = '{"doc": "a <think>tag</think> inside a string", "k": 1}'
        extraction = extract_json(payload)
        assert extraction.valid is True
        assert extraction.value == {"doc": "a <think>tag</think> inside a string", "k": 1}
        assert extraction.preparse_used is False

    def test_the_benign_repairs_are_used_and_reported(self) -> None:
        cases = [
            ('```json\n{"a": 1}\n```', "strip_markdown_fence"),
            ('Here it is: {"a": 1} — done.', "strip_surrounding_prose"),
            ('Anchor [1, 517] shifted.\n{"a": 1}', "strip_surrounding_prose"),
            ('Snippet: async () => {\nSpan [1, 3792].\n{"a": 1}', "strip_surrounding_prose"),
            ('{"a": 1,}', "strip_trailing_comma"),
            ('<think>The chunk is short.</think>\n{"a": 1}', "strip_think_block"),
        ]
        for raw, reason in cases:
            extraction = extract_json(raw)
            assert extraction.valid is True, raw
            assert extraction.value == {"a": 1}, raw
            assert extraction.preparse_used is True, raw
            assert extraction.preparse_reason == reason, raw

    def test_a_structural_error_keeps_the_exact_diagnostic(self) -> None:
        extraction = extract_json('{"a": }')
        assert extraction.valid is False
        assert extraction.value is None
        assert extraction.error_detail is not None
        assert extraction.error_detail.startswith("JSONDecodeError at line 1, column ")
        assert "HERE" in extraction.error_detail
        truncated = extract_json('{"action": "update", "text": "claim [546] truncated')
        assert truncated.valid is False
        assert truncated.value is None

    def test_depth_zero_scan_never_extracts_nested_object_from_broken_outer_json(self) -> None:
        # (a) Missing closing '}' on outer item object must return valid=False (triggering retry).
        malformed_nested = (
            '{"items":[{"id":"DPD-Q4APMS","action":"confirm",'
            '"record":{"kind":"dependent","id":"DPD-Q4APMS","fields":{"document":"mcp/README.md"},'
            '"history_row":{"subject":"DPD-Q4APMS","disposition":"changed","reason":"ok"}}]}'
        )
        ex_nested = extract_json(malformed_nested)
        assert ex_nested.valid is False and ex_nested.value is None
        # (b) Prose + broken outer object/array must return valid=False.
        assert extract_json('Here: {broken {"inner": 1}}').valid is False
        assert extract_json('[{"inner": 1}, broken]').valid is False
        # (c) Prose + valid outer object extracts cleanly.
        ex_valid = extract_json('Here is the JSON:\n{"items": [{"id": "DPD-1"}]}\nThanks.')
        assert ex_valid.valid is True
        assert ex_valid.value == {"items": [{"id": "DPD-1"}]}
        assert ex_valid.preparse_reason == "strip_surrounding_prose"

    def test_unclosed_nested_object_json_triggers_openai_json_retry(self) -> None:
        padding = "confirmed dependency detail " * 5
        malformed_nested = (
            '{"items":[{"id":"DPD-Q4APMS","action":"confirm",'
            '"record":{"kind":"dependent","id":"DPD-Q4APMS","fields":{"document":"mcp/README.md"},'
            f'"history_row":{{"subject":"DPD-Q4APMS","disposition":"changed","reason":"{padding}"}}}}]}}'
        )
        ex = extract_json(malformed_nested)
        assert ex.valid is False and ex.error_detail is not None
        assert "JSONDecodeError at line 1, column " in ex.error_detail
        assert "<-- HERE" in ex.error_detail
        assert "you opened 5 '{' and closed 4 '}'; 1 object(s) unclosed" in ex.error_detail
        assert "the object opened at line 1 col 11 is not closed before ']' at line 1 col " in (
            ex.error_detail
        )
        assert len(ex.error_detail) > 150

        fixed = '{"items":[{"id":"DPD-Q4APMS","action":"confirm"}]}'
        replies = iter([malformed_nested, fixed])
        sent_bodies: list[dict[str, Any]] = []

        def _handler(req: httpx.Request) -> httpx.Response:
            sent_bodies.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, json={"choices": [{"message": {"content": next(replies)}}]})

        backend = OpenAICompatBackend(
            OpenAICompatProfileConfig(
                base_url="http://127.0.0.1:0/v1", model="synth", max_context=64_000
            ),
            transport=httpx.MockTransport(_handler),
        )
        res = backend.complete_json(_request("c19", "s19"))
        backend.close()
        assert res.ok is True and res.retries_used == 1
        assert res.parsed_json == {"items": [{"id": "DPD-Q4APMS", "action": "confirm"}]}
        assert all("response_format" not in body for body in sent_bodies)
        retry_msg = sent_bodies[1]["messages"][-1]["content"]
        assert "2-space indented multi-line JSON" in retry_msg
        assert "you opened 5 '{' and closed 4 '}'" in retry_msg


class TestTokenGate:
    def test_prompt_budget_follows_window_without_arbitrary_ceiling_and_refuses_too_small(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        margin = PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS
        assert compute_prompt_budget(32_768, 16_384) == 32_768 - 16_384 - margin
        assert compute_prompt_budget(262_144, 16_384) == 262_144 - 16_384 - margin
        assert compute_prompt_budget(1_000_000, 16_384) == 1_000_000 - 16_384 - margin
        assert (
            compute_prompt_budget(200_000, 16_384, overhead_tokens=32_768)
            == 200_000 - 16_384 - 32_768 - margin
        )
        with pytest.raises(CurationBackendError, match="minimum"):
            compute_prompt_budget(24_000, 16_384)
        with pytest.raises(CurationBackendError, match="minimum"):
            OpenAICompatBackend(
                OpenAICompatProfileConfig(
                    base_url="http://127.0.0.1:8080/v1", model="q", max_context=24_000
                )
            )
        local_small = OpenAICompatBackend(
            OpenAICompatProfileConfig(
                base_url="http://127.0.0.1:8080/v1", model="q", max_context=65_536
            )
        )
        local_large = OpenAICompatBackend(
            OpenAICompatProfileConfig(
                base_url="http://127.0.0.1:8080/v1", model="q", max_context=262_144
            )
        )
        assert local_large.prompt_budget() > local_small.prompt_budget()
        assert local_large.prompt_budget() == 262_144 - 16_384 - margin
        assert local_large.prompt_budget(4_096) == 262_144 - 4_096 - margin
        seat = HostSeatBackend(
            _config(tmp_path), HostSeatProfileConfig(harness="claude", max_context=200_000)
        )
        assert seat.prompt_budget() == 200_000 - 16_384 - 32_768 - margin
        assert count_tokens("hello world") > 0

        def unreadable(name: str):
            raise OSError(f"stat the vendored vocabulary: {name}")

        monkeypatch.setattr(token_gate, "_encoding", unreadable)
        assert count_tokens("abcdefgh") == 2


def _completion_handler(seen: list[httpx.Request], body: dict[str, Any]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=body)

    return handler


class TestOpenAICompat:
    def test_a_local_server_needs_no_key_and_reports_both_cache_tiers(self) -> None:
        seen: list[httpx.Request] = []
        openai_body = {
            "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 11,
                "completion_tokens": 4,
                "prompt_tokens_details": {"cached_tokens": 7},
            },
        }
        llama_body = {
            "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 4},
            "timings": {"cache_n": 3},
        }
        profile = OpenAICompatProfileConfig(
            base_url="http://127.0.0.1:8080/v1",
            model="qwen3",
            max_context=32_768,
            extra_body={"top_k": 20, "model": "hijacked", "max_tokens": 7},
        )
        transport = httpx.MockTransport(_completion_handler(seen, openai_body))
        with OpenAICompatBackend(profile, transport=transport) as backend:
            result = backend.complete_json(_request(shared_prefix="SHARED"))
            overridden = backend.complete_json(_request("call-2", max_tokens=123))
        assert result.ok is True
        assert result.parsed_json == {"ok": True}
        assert (result.prompt_tokens, result.completion_tokens, result.cached_tokens) == (11, 4, 7)
        assert (result.finish_reason, result.retries_used) == ("stop", 0)
        payload = json.loads(seen[0].content)
        assert payload["top_k"] == 20
        assert "response_format" not in payload
        assert payload["model"] == "qwen3"
        assert payload["temperature"] == 0.0
        assert payload["max_tokens"] == 16_384
        assert payload["messages"][1] == {"role": "user", "content": "SHARED"}
        assert json.loads(seen[1].content)["max_tokens"] == 123
        assert "authorization" not in seen[0].headers
        assert overridden.ok is True

        llama_seen: list[httpx.Request] = []
        llama = OpenAICompatBackend(
            OpenAICompatProfileConfig(
                base_url="http://127.0.0.1:8080/v1", model="qwen3", max_context=32_768
            ),
            transport=httpx.MockTransport(_completion_handler(llama_seen, llama_body)),
        )
        with llama:
            assert llama.complete_json(_request()).cached_tokens == 3

    def test_the_key_is_never_printed_and_a_missing_one_fails_loud(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        key = "sk-secret-key-value-1234567890"

        def leak(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == f"Bearer {key}"
            return httpx.Response(401, text="x" * 390 + key + " tail")

        profile = OpenAICompatProfileConfig(
            base_url="http://127.0.0.1:8080/v1",
            model="qwen3",
            max_context=32_768,
            api_key_env="AR_CURATION_TEST_KEY",
        )
        monkeypatch.setenv("AR_CURATION_TEST_KEY", key)
        backend = OpenAICompatBackend(profile, transport=httpx.MockTransport(leak))
        with backend:
            refused = backend.complete_json(_request())
        assert (refused.error or "").startswith("final_status 401:")
        assert key[:8] not in (refused.error or "")
        assert "sk-" not in (refused.error or "")

        malformed = OpenAICompatBackend(
            OpenAICompatProfileConfig(
                base_url="http://127.0.0.1:80x/v1", model="qwen3", max_context=32_768
            )
        )
        with malformed:
            assert (malformed.complete_json(_request()).error or "").startswith("invalid_url")

        redirected = OpenAICompatBackend(
            profile, transport=httpx.MockTransport(lambda _request: httpx.Response(302))
        )
        with redirected:
            assert (redirected.complete_json(_request()).error or "").startswith("status_error 302")

        monkeypatch.delenv("AR_CURATION_TEST_KEY")
        missing = OpenAICompatBackend(
            profile, transport=httpx.MockTransport(lambda _request: httpx.Response(200))
        )
        with pytest.raises(CurationBackendError, match="AR_CURATION_TEST_KEY"):
            missing.complete_json(_request())

    def test_a_transient_status_is_retried_then_answered(self) -> None:
        attempts: list[int] = []

        def handler(_request: httpx.Request) -> httpx.Response:
            attempts.append(1)
            if len(attempts) == 1:
                return httpx.Response(429, text="slow down")
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": 1}'}}]})

        profile = OpenAICompatProfileConfig(
            base_url="http://127.0.0.1:8080/v1", model="qwen3", max_context=32_768
        )
        backend = OpenAICompatBackend(
            profile, transport=httpx.MockTransport(handler), sleep=lambda _s: None
        )
        with backend:
            result = backend.complete_json(_request())
        assert (result.ok, len(attempts)) == (True, 2)

    def test_an_invalid_json_reply_is_repaired_with_the_exact_diagnostic(self) -> None:
        seen: list[dict[str, Any]] = []
        bodies = ['{"a": }', '{"a": 1}']

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content))
            return httpx.Response(
                200, json={"choices": [{"message": {"content": bodies[len(seen) - 1]}}]}
            )

        profile = OpenAICompatProfileConfig(
            base_url="http://127.0.0.1:8080/v1", model="qwen3", max_context=32_768
        )
        backend = OpenAICompatBackend(profile, transport=httpx.MockTransport(handler))
        with backend:
            result = backend.complete_json(_request())
        assert result.ok is True
        assert result.retries_used == 1
        assert "JSONDecodeError at line 1, column" in seen[1]["messages"][-1]["content"]

    def test_over_budget_request_fails_closed_without_sending_or_truncating(self) -> None:
        seen: list[httpx.Request] = []
        profile = OpenAICompatProfileConfig(
            base_url="http://127.0.0.1:8080/v1",
            model="qwen3",
            max_context=32_768,
            max_tokens=16_384,
        )
        backend = OpenAICompatBackend(
            profile, transport=httpx.MockTransport(_completion_handler(seen, {}))
        )
        huge_prefix = "diff line content " * 4_500
        with backend:
            result = backend.complete_json(_request(shared_prefix=huge_prefix))
        assert result.ok is False
        assert seen == []
        err = result.error or ""
        assert err.startswith("slice_overflow:")
        assert "system=" in err
        assert "shared_prefix=" in err
        assert "user=" in err
        assert str(backend.prompt_budget()) in err
        assert backend.profile_fingerprint()["sha256"] in err


class TestHostSeat:
    def test_a_reply_is_parsed_and_the_seat_is_archived_on_close(self, tmp_path: Path) -> None:
        host = FakeHost([_ended('{"aligned": true}')])
        backend = _seat_backend(tmp_path, host)
        result = backend.complete_json(_request())
        agent_id = host.launches[0].agent_id
        folder = Path(host.launches[0].placement.folder)
        assert result.ok is True
        assert result.parsed_json == {"aligned": True}
        assert host.seat_reads == 0
        assert folder.is_dir()
        assert folder.name == SCRATCH_FOLDER_NAME
        assert stat.S_IMODE(os.lstat(folder).st_mode) == 0o700
        assert list(folder.iterdir()) == []
        backend.close()
        assert host.archived == [agent_id]
        assert folder.is_dir()
        assert list(folder.iterdir()) == []

        worktree = tmp_path / "worktree"
        worktree.mkdir()
        refused = HostSeatBackend(
            _config(tmp_path),
            HostSeatProfileConfig(
                harness="claude",
                max_context=200_000,
                timeout_seconds=1.0,  # load-independent: fake host clock drives the deadline
            ),
            HostSeatOptions(
                host=cast(SeatHost, FakeHost([_ended('{"a": 1}')])),
                scratch_parent=worktree,
                forbidden_roots=(worktree,),
                clock=_Clock(),
            ),
        )
        with pytest.raises(CurationBackendError, match="outside every code and memory worktree"):
            refused.complete_json(_request())
        assert not (worktree / SCRATCH_FOLDER_NAME).exists()

    def test_the_first_prompt_is_a_sent_turn_and_every_turn_reads_its_own_id(
        self, tmp_path: Path
    ) -> None:
        host = FakeHost([TurnRead(state="running", turn_id="turn-9"), _ended('{"a": 1}')])
        profile = HostSeatProfileConfig(
            harness="claude",
            max_context=200_000,
            reuse_session=True,
            timeout_seconds=1.0,  # load-independent: fake host clock drives the deadline
        )
        backend = _seat_backend(tmp_path, host, profile=profile)
        first = backend.complete_json(_request("call-1", "slice-a"))
        second = backend.complete_json(_request("call-2", "slice-b"))
        backend.close()
        assert (first.ok, second.ok) == (True, True)
        assert host.launches[0].prompt is None
        assert host.sent[0].text == "Chunk: alpha"
        assert host.queries[0].message_id == "call-1-turn-1"
        assert host.queries[0].wait_ms == 1_000
        # The running answer's own turn id is followed by the next read.
        assert host.queries[1].turn_id == "turn-9"
        assert len(host.launches) == 1
        assert {query.message_id for query in host.queries} == {
            "call-1-turn-1",
            "call-2-turn-2",
        }

    def test_a_distinct_slice_gets_a_fresh_seat_when_reuse_is_disabled(
        self, tmp_path: Path
    ) -> None:
        host = FakeHost([_ended('{"a": 1}'), _ended('{"b": 2}')])
        backend = _seat_backend(
            tmp_path,
            host,
            profile=HostSeatProfileConfig(
                harness="claude",
                max_context=200_000,
                reuse_session=False,
                timeout_seconds=1.0,  # load-independent: fake host clock drives the deadline
            ),
        )
        backend.complete_json(_request("call-1", "slice-a"))
        first_folder = Path(host.launches[0].placement.folder)
        backend.complete_json(_request("call-2", "slice-b"))
        second_folder = Path(host.launches[1].placement.folder)
        backend.close()
        assert len(host.launches) == 2
        assert host.launches[0].agent_id != host.launches[1].agent_id
        assert host.launches[0].agent_id in host.archived
        assert second_folder == first_folder
        assert second_folder.is_dir()

    def test_reuse_session_deduplicates_prefix_tracks_dual_tokens_and_rotates(
        self, tmp_path: Path
    ) -> None:
        host = FakeHost([_ended('{"t": 1}'), _ended('{"t": 2}'), _ended('{"t": 3}')])
        # Window=48_000, overhead=1_024, max_tokens=8_192 -> rotate_threshold=14_208
        profile = HostSeatProfileConfig(
            harness="claude",
            max_context=48_000,
            max_tokens=8_192,
            harness_overhead_tokens=1_024,
            reuse_session=True,
            timeout_seconds=1.0,  # load-independent: fake host clock drives the deadline
        )
        backend = _seat_backend(tmp_path, host, profile=profile)
        shared = "SHARED_PREFIX_TOKEN " * 800
        r1 = backend.complete_json(_request("c1", "s1", shared_prefix=shared))
        retained_after_t1 = backend.retained_tokens
        billed_after_t1 = backend.billed_tokens
        r2 = backend.complete_json(_request("c2", "s2", shared_prefix=shared))
        retained_after_t2 = backend.retained_tokens
        billed_after_t2 = backend.billed_tokens
        assert (r1.ok, r2.ok) == (True, True)
        assert len(host.launches) == 1
        assert "SHARED_PREFIX_TOKEN" in host.sent[0].text
        assert "SHARED_PREFIX_TOKEN" not in host.sent[1].text
        assert host.sent[1].text.startswith("Use the LEAF SHARED CONTEXT provided in Turn 1.\n\n")
        # Turn 1 bills retained + overhead; Turn 2 bills full retained window + overhead (cumulative).
        assert billed_after_t1 == retained_after_t1 + profile.harness_overhead_tokens
        assert retained_after_t2 - retained_after_t1 < count_tokens(shared)
        assert billed_after_t2 == (
            billed_after_t1 + retained_after_t2 + profile.harness_overhead_tokens
        )
        assert backend.peak_retained_tokens == retained_after_t2
        assert backend.session_telemetry() == {
            "retainedTokens": retained_after_t2,
            "peakRetainedTokens": retained_after_t2,
            "billedTokens": billed_after_t2,
            "seatRotations": 0,
        }
        # Turn 3 pushes retained + next_turn_est past rotate_threshold -> proactive rotation!
        big_user = "extra context item " * 4_500
        r3 = backend.complete_json(
            LLMCallRequest(
                phase="chunk",
                call_id="c3",
                slice_key="s3",
                system_prompt="You curate one chunk.",
                user_prompt=big_user,
                shared_prefix=shared,
            )
        )
        backend.close()
        assert r3.ok is True
        assert len(host.launches) == 2
        assert backend.seat_rotations == 1
        assert host.launches[0].agent_id in host.archived
        assert "SHARED_PREFIX_TOKEN" in host.sent[2].text

    def test_mid_leaf_later_turn_on_reused_seat_rotates_and_resends_prefix(
        self, tmp_path: Path
    ) -> None:
        host = FakeHost(
            [
                _ended('{"t": 1}'),
                TurnRead(state="ended", later_turn=True, reason="newer_turn"),
                _ended('{"t": 2}'),
            ]
        )
        profile = HostSeatProfileConfig(harness="claude", max_context=120_000, reuse_session=True)
        backend = _seat_backend(tmp_path, host, profile=profile)
        shared = "PREFIX_FOR_LATER_TURN " * 50
        r1 = backend.complete_json(_request("c1", "s1", shared_prefix=shared))
        r2 = backend.complete_json(_request("c2", "s2", shared_prefix=shared))
        backend.close()
        assert (r1.ok, r2.ok) == (True, True)
        assert len(host.launches) == 2
        assert backend.seat_rotations == 1
        assert "PREFIX_FOR_LATER_TURN" in host.sent[-1].text

    def test_mid_leaf_unavailable_on_reused_seat_rotates_and_resends_prefix(
        self, tmp_path: Path
    ) -> None:
        host = FakeHost(
            [
                _ended('{"t": 1}'),
                TurnRead(state="unavailable", reason="session_compacted_or_lost"),
                _ended('{"t": 2}'),
            ],
            reading=AgentReading(lifecycle="closed"),
        )
        backend = _seat_backend(tmp_path, host)
        first = backend.complete_json(_request("c1", "s1", shared_prefix="PREFIX_BODY"))
        second = backend.complete_json(_request("c2", "s2", shared_prefix="PREFIX_BODY"))
        backend.close()
        assert (first.ok, second.ok) == (True, True)
        assert len(host.launches) == 2
        assert backend.seat_rotations == 1
        assert host.launches[0].agent_id in host.archived
        assert "PREFIX_BODY" in host.sent[0].text
        assert "PREFIX_BODY" not in host.sent[1].text
        assert "PREFIX_BODY" in host.sent[2].text

    def test_the_launch_carries_the_real_exclusion_record_and_a_codex_seat_is_refused(
        self, tmp_path: Path
    ) -> None:
        host = FakeHost([_ended('{"a": 1}')])
        backend = _seat_backend(tmp_path, host)
        backend.complete_json(_request())
        launch = host.launches[0]
        assert launch.tool_server is None
        assert launch.host_denied_tools == ("Bash", CLAUDE_OTHER_SERVER_RULE)
        call = PaseoHost().build_launch(launch)
        record = call["serverExclusion"]
        assert record["mode"] == EXCLUSION_MODE_CLAUDE
        assert exclusion_keeps_copy_out(record)
        assert call["agent"]["providerOptions"]["disallowedTools"] == [
            "Bash",
            CLAUDE_OTHER_SERVER_RULE,
        ]
        assert "mcpServers" not in call["agent"]
        assert "prompt" not in call["agent"]
        assert host.run_calls[0]["serverExclusion"] == record

        # An ordinary role launch with no task server keeps its configured denied tools alone.
        ordinary = PaseoHost().build_launch(
            SeatLaunch(
                agent_id="ordinary-agent",
                request_id="ordinary-request",
                role="curator",
                provider="claude",
                title="ordinary",
                labels={},
                recovery_note="You curate one chunk.",
                prompt=None,
                tool_server=None,
                placement=WorkspacePlacement(folder=str(tmp_path)),
                choices=SeatChoices(),
                host_denied_tools=("Bash",),
            )
        )
        assert "serverExclusion" not in ordinary
        disallowed = ordinary["agent"].get("providerOptions", {}).get("disallowedTools", [])
        assert CLAUDE_OTHER_SERVER_RULE not in disallowed

        codex_host = FakeHost([_ended('{"a": 1}')])
        codex = _seat_backend(
            tmp_path / "codex",
            codex_host,
            profile=HostSeatProfileConfig(
                harness="codex",
                max_context=200_000,
                timeout_seconds=1.0,  # load-independent: fake host clock drives the deadline
            ),
        )
        result = codex.complete_json(_request())
        assert (result.ok, result.error) == (False, "tool_copy_not_excluded")
        assert codex_host.run_calls == []

    def test_every_launch_has_a_fresh_hyphenated_identity(self, tmp_path: Path) -> None:
        first_host = FakeHost([_ended('{"a": 1}')])
        other_host = FakeHost([_ended('{"a": 1}')])
        first = _seat_backend(tmp_path / "one", first_host)
        other = _seat_backend(tmp_path / "two", other_host)
        first.complete_json(_request())
        other.complete_json(_request())
        launch, other_launch = first_host.launches[0], other_host.launches[0]
        uuid_shape = re.compile(
            r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
        )
        for value in (launch.agent_id, launch.request_id):
            assert uuid_shape.match(value), value
        assert launch.agent_id != other_launch.agent_id
        assert launch.request_id != other_launch.request_id
        assert launch.recovery_note == f"You curate one chunk.\n\n{JSON_ONLY_NOTE}"
        first.close()
        other.close()

    def test_a_permission_a_failed_turn_and_a_dead_seat_fail_closed(self, tmp_path: Path) -> None:
        permission_host = FakeHost([TurnRead(state="permission", permission="Bash")])
        permission = _seat_backend(tmp_path / "permission", permission_host)
        refused = permission.complete_json(_request())
        permission.close()
        assert (refused.ok, refused.error) == (False, "permission_refused")
        assert refused.tool_calls_detected is True
        assert refused.finish_reason == "permission_refused"
        assert permission_host.archived == [permission_host.launches[0].agent_id]

        failed_host = FakeHost([TurnRead(state="ended", outcome="failed")])
        failed = _seat_backend(tmp_path / "failed", failed_host)
        assert failed.complete_json(_request()).error == "seat_turn_failed: failed"

        archived_host = FakeHost(
            [TurnRead(state="unavailable", reason="gone")], AgentReading(archived=True)
        )
        archived = _seat_backend(tmp_path / "archived", archived_host)
        assert archived.complete_json(_request()).error == "seat_archived"
        assert archived_host.seat_reads == 1

        unreachable_host = FakeHost(
            [TurnRead(state="unavailable", reason="no answer")],
            AgentReading(reachable=False, unreachable_reason="daemon down"),
        )
        unreachable = _seat_backend(tmp_path / "unreachable", unreachable_host)
        assert unreachable.complete_json(_request()).error == "seat_unreachable:daemon down"

        error_host = FakeHost(
            [TurnRead(state="unavailable", reason="gone")], AgentReading(lifecycle="error")
        )
        error = _seat_backend(tmp_path / "error", error_host)
        assert error.complete_json(_request()).error == "seat_error:error"

    def test_a_host_failure_and_an_uncertain_launch_archive_the_minted_id(
        self, tmp_path: Path
    ) -> None:
        failure_host = FakeHost([_ended('{"a": 1}')])
        failure_host.turn_failure = HostCallFailure("bridge-down", "the host did not answer")
        failure = _seat_backend(tmp_path / "failure", failure_host)
        result = failure.complete_json(_request())
        assert (result.ok, result.error) == (False, "host_failure:bridge-down")
        assert failure_host.archived == [failure_host.launches[0].agent_id]

        raising_host = FakeHost([_ended('{"a": 1}')])
        raising_host.launch_failure = HostCallFailure("bridge-down", "the host did not answer")
        raising = _seat_backend(tmp_path / "raising", raising_host)
        assert raising.complete_json(_request()).error == "host_failure:bridge-down"
        assert raising_host.archived == [raising_host.launches[0].agent_id]

        uncertain_host = FakeHost()
        uncertain_host.launch_outcome = LaunchOutcome(kind="no-answer", code="timeout")
        uncertain = _seat_backend(tmp_path / "uncertain", uncertain_host)
        assert uncertain.complete_json(_request()).error == "launch_timeout"
        assert uncertain_host.archived == [uncertain_host.launches[0].agent_id]

        lost_host = FakeHost()
        lost_host.launch_outcome = LaunchOutcome(
            kind="refused", code="lost", lost_agent_id="lost-agent"
        )
        lost = _seat_backend(tmp_path / "lost", lost_host)
        assert lost.complete_json(_request()).error == "launch_lost"
        assert set(lost_host.archived) == {lost_host.launches[0].agent_id, "lost-agent"}

        interrupted_host = FakeHost([_ended('{"a": 1}')])
        interrupted_host.turn_failure = KeyboardInterrupt()
        interrupted = _seat_backend(tmp_path / "interrupted", interrupted_host)
        with pytest.raises(KeyboardInterrupt):
            interrupted.complete_json(_request())
        assert interrupted_host.archived == [interrupted_host.launches[0].agent_id]

    def test_an_exhausted_json_repair_retires_the_seat(self, tmp_path: Path) -> None:
        host = FakeHost([_ended("not json at all")])
        backend = _seat_backend(tmp_path, host)
        result = backend.complete_json(_request(max_json_retries=0))
        assert (result.ok, result.error) == (False, "json_invalid")
        assert host.archived == [host.launches[0].agent_id]
        backend.close()

    def test_a_prompt_over_the_message_bound_travels_as_one_scratch_file(
        self, tmp_path: Path
    ) -> None:
        host = FakeHost([_ended('{"a": 1}')])
        profile = HostSeatProfileConfig(
            harness="claude",
            max_context=200_000,
            max_message_chars=4,
            timeout_seconds=1.0,  # load-independent: fake host clock drives the deadline
        )
        backend = _seat_backend(tmp_path, host, profile=profile)
        backend.complete_json(_request())
        text = host.sent[0].text
        folder = Path(host.launches[0].placement.folder)
        files = list(folder.iterdir())
        assert "Read ONLY that one file" in text
        assert len(files) == 1
        assert files[0].name.startswith("prompt-") and files[0].name.endswith("-call-1.txt")
        assert stat.S_IMODE(os.lstat(files[0]).st_mode) == 0o600
        assert files[0].read_text(encoding="utf-8") == "Chunk: alpha"
        backend.close()
        assert folder.is_dir()
        assert list(folder.iterdir()) == []

    def test_single_scratch_folder_reused_across_rotations_and_backends(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert not hasattr(host_seat_scratch, "remove_scratch")
        assert not hasattr(host_seat_scratch, "SCRATCH_PREFIX")

        xdg_state = tmp_path / "xdg_state"
        monkeypatch.setenv("XDG_STATE_HOME", str(xdg_state))
        default_dir = ensure_scratch_root()
        assert default_dir == (xdg_state / "agents-remember" / SCRATCH_FOLDER_NAME).resolve()
        assert stat.S_IMODE(os.lstat(default_dir).st_mode) == 0o700

        monkeypatch.setenv("XDG_STATE_HOME", "relative/state")
        with pytest.raises(CurationBackendError, match="XDG_STATE_HOME must be an absolute path"):
            ensure_scratch_root()

        shared_parent = tmp_path / "shared_parent"
        profile = HostSeatProfileConfig(
            harness="claude",
            max_context=200_000,
            reuse_session=False,
            timeout_seconds=1.0,  # load-independent: fake host clock drives the deadline
        )
        host_a = FakeHost([_ended('{"a": 1}'), _ended('{"a": 2}')])
        host_b = FakeHost([_ended('{"b": 1}')])
        backend_a = _seat_backend(tmp_path, host_a, profile=profile, scratch_parent=shared_parent)
        backend_b = _seat_backend(tmp_path, host_b, profile=profile, scratch_parent=shared_parent)
        backend_a.complete_json(_request("c1", "slice-a"))
        backend_a.complete_json(_request("c2", "slice-b"))
        backend_b.complete_json(_request("c1", "slice-a"))
        backend_a.close()
        backend_b.close()
        folders = {Path(launch.placement.folder) for launch in (*host_a.launches, *host_b.launches)}
        assert folders == {(shared_parent / SCRATCH_FOLDER_NAME).resolve()}

    def test_interleaved_backends_isolate_prompt_files_without_cross_deletion(
        self, tmp_path: Path
    ) -> None:
        shared_parent = tmp_path / "shared"
        profile = HostSeatProfileConfig(
            harness="claude",
            max_context=200_000,
            max_message_chars=4,
            timeout_seconds=1.0,  # load-independent: fake host clock drives the deadline
        )
        host_a, host_b = FakeHost([_ended('{"a": 1}')]), FakeHost([_ended('{"b": 2}')])
        backend_a = _seat_backend(tmp_path, host_a, profile=profile, scratch_parent=shared_parent)
        backend_b = _seat_backend(tmp_path, host_b, profile=profile, scratch_parent=shared_parent)
        req_a = LLMCallRequest(
            phase="chunk",
            call_id="call-0001",
            slice_key="s1",
            system_prompt="You curate one chunk.",
            user_prompt="Payload Alpha",
        )
        req_b = LLMCallRequest(
            phase="chunk",
            call_id="call-0001",
            slice_key="s1",
            system_prompt="You curate one chunk.",
            user_prompt="Payload Beta",
        )
        assert backend_a.complete_json(req_a).ok is True
        assert backend_b.complete_json(req_b).ok is True
        folder = Path(host_a.launches[0].placement.folder)
        assert folder == Path(host_b.launches[0].placement.folder)
        live_files = sorted(folder.iterdir())
        assert len(live_files) == 2
        assert {p.read_text(encoding="utf-8") for p in live_files} == {
            "Payload Alpha",
            "Payload Beta",
        }
        assert all(stat.S_IMODE(os.lstat(p).st_mode) == 0o600 for p in live_files)

        backend_a.close()
        remaining = list(folder.iterdir())
        assert [p.read_text(encoding="utf-8") for p in remaining] == ["Payload Beta"]
        backend_b.close()
        assert folder.is_dir() and list(folder.iterdir()) == []

        # O_EXCL prevents colliding prompt file writes on identical (seat_token, call_id).
        created = write_prompt_file(folder, "seat-tok", "call-0001", "first")
        with pytest.raises(CurationBackendError, match="exclusively"):
            write_prompt_file(folder, "seat-tok", "call-0001", "second")
        assert created.read_text(encoding="utf-8") == "first"
        created.unlink()

    def test_scratch_root_refuses_symlink_non_dir_wrong_uid_loose_mode_and_forbidden_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sym_parent = tmp_path / "sym_parent"
        sym_parent.mkdir()
        real_dir = tmp_path / "real_dir"
        real_dir.mkdir(mode=0o700)
        (sym_parent / SCRATCH_FOLDER_NAME).symlink_to(real_dir)
        with pytest.raises(CurationBackendError, match="symlink"):
            ensure_scratch_root(parent=sym_parent)

        file_parent = tmp_path / "file_parent"
        file_parent.mkdir()
        (file_parent / SCRATCH_FOLDER_NAME).write_text("not a dir", encoding="utf-8")
        with pytest.raises(CurationBackendError, match="not a directory"):
            ensure_scratch_root(parent=file_parent)

        loose_parent = tmp_path / "loose_parent"
        loose_parent.mkdir()
        loose_dir = loose_parent / SCRATCH_FOLDER_NAME
        loose_dir.mkdir()
        os.chmod(loose_dir, 0o777)
        with pytest.raises(CurationBackendError, match="loose permissions"):
            ensure_scratch_root(parent=loose_parent)
        assert stat.S_IMODE(os.lstat(loose_dir).st_mode) == 0o777

        forbidden_parent = tmp_path / "forbidden_parent"
        forbidden_target = forbidden_parent / SCRATCH_FOLDER_NAME
        with pytest.raises(CurationBackendError, match="outside every code and memory worktree"):
            ensure_scratch_root(parent=forbidden_parent, forbidden_roots=(forbidden_target,))
        assert not forbidden_target.exists()

        uid_parent = tmp_path / "uid_parent"
        ensure_scratch_root(parent=uid_parent)
        real_uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
        with pytest.raises(CurationBackendError, match="owned by uid"):
            ensure_scratch_root(parent=uid_parent)

    def test_scratch_startup_sweep_removes_stale_prompt_files_only(self, tmp_path: Path) -> None:
        parent = tmp_path / "sweep_parent"
        folder = ensure_scratch_root(parent=parent)
        now_ts = 1_700_100_000.0
        stale = folder / "prompt-oldseat-call-1.txt"
        fresh = folder / "prompt-liveseat-call-2.txt"
        unrelated = folder / "notes.txt"
        link = folder / "prompt-link-call-3.txt"
        for path in (stale, fresh, unrelated):
            path.write_text("data", encoding="utf-8")
        link.symlink_to(fresh)
        stale_ts = now_ts - STALE_PROMPT_MAX_AGE_SECONDS - 60
        old_ts = now_ts - STALE_PROMPT_MAX_AGE_SECONDS * 2
        os.utime(stale, (stale_ts, stale_ts))
        os.utime(fresh, (now_ts - 3600, now_ts - 3600))
        os.utime(unrelated, (old_ts, old_ts))

        ensure_scratch_root(parent=parent, now=lambda: now_ts)
        assert not stale.exists()
        assert fresh.exists() and unrelated.exists() and link.is_symlink()

    def test_prompt_files_unlinked_on_rotation_failure_exhausted_repair_and_interrupt(
        self, tmp_path: Path
    ) -> None:
        profile = HostSeatProfileConfig(
            harness="claude",
            max_context=200_000,
            max_message_chars=4,
            reuse_session=False,
            timeout_seconds=1.0,  # load-independent: fake host clock drives the deadline
        )
        parent = tmp_path / "exit_paths"
        expected_folder = (parent / SCRATCH_FOLDER_NAME).resolve()

        rot = _seat_backend(
            tmp_path,
            FakeHost([_ended('{"a": 1}'), _ended('{"a": 2}')]),
            profile=profile,
            scratch_parent=parent,
        )
        assert rot.complete_json(_request("c1", "slice-a")).ok is True
        first_files = list(expected_folder.iterdir())
        assert len(first_files) == 1
        assert rot.complete_json(_request("c2", "slice-b")).ok is True
        second_files = list(expected_folder.iterdir())
        assert len(second_files) == 1 and second_files[0] != first_files[0]
        assert not first_files[0].exists()
        rot.close()
        assert list(expected_folder.iterdir()) == []

        fail = _seat_backend(
            tmp_path,
            FakeHost([TurnRead(state="ended", outcome="failed")]),
            profile=profile,
            scratch_parent=parent,
        )
        assert fail.complete_json(_request("c3")).ok is False
        assert list(expected_folder.iterdir()) == []

        bad = _seat_backend(
            tmp_path, FakeHost([_ended("not json")]), profile=profile, scratch_parent=parent
        )
        assert bad.complete_json(_request("c4", max_json_retries=0)).ok is False
        assert list(expected_folder.iterdir()) == []

        int_host = FakeHost([_ended('{"a": 1}')])
        int_host.turn_failure = KeyboardInterrupt()
        interrupted = _seat_backend(tmp_path, int_host, profile=profile, scratch_parent=parent)
        with pytest.raises(KeyboardInterrupt):
            interrupted.complete_json(_request("c5"))
        assert list(expected_folder.iterdir()) == [] and expected_folder.is_dir()


class TestFactory:
    def _settings(self) -> AgenticSettings:
        return AgenticSettings(
            curator_pipeline=KernelCuratorPipelineSettings(
                default_profile="local",
                profiles={
                    "local": CuratorProfileSettings(
                        kind="openai_compatible",
                        base_url="http://127.0.0.1:8080/v1",
                        model="qwen3",
                        max_context=32_768,
                    ),
                    "cloud": CuratorProfileSettings(
                        kind="host_seat", harness="claude", max_context=200_000
                    ),
                },
            )
        )

    def test_factory_builds_the_named_backend_and_refuses_an_unknown_profile(
        self, tmp_path: Path
    ) -> None:
        settings = self._settings()
        config = _config(tmp_path)
        assert isinstance(factory.build_backend(settings, config), OpenAICompatBackend)
        assert isinstance(factory.build_backend(settings, config, "cloud"), HostSeatBackend)
        with pytest.raises(CurationBackendError, match="known: cloud, local"):
            factory.build_backend(settings, config, "missing")
        with pytest.raises(CurationBackendError, match="defaultProfile"):
            factory.build_backend(AgenticSettings(), config)
