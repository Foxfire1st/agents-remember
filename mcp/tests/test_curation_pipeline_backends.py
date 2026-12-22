"""Hermetic checks of the curated-pipeline backends: parse, cap, HTTP plugin and host seat."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import unittest
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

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
    host_seat,
    host_seat_scratch,
    token_gate,
)
from agents_remember.application.curation_pipeline.backends.host_seat import (
    HostSeatBackend,
    HostSeatOptions,
    SeatHost,
)
from agents_remember.application.curation_pipeline.backends.json_extract import extract_json
from agents_remember.application.curation_pipeline.backends.openai_compat import (
    OpenAICompatBackend,
)
from agents_remember.application.curation_pipeline.backends.preflight import (
    _probe_openai_endpoint,
    probe_openai_structured_output,
)
from agents_remember.application.curation_pipeline.backends.token_gate import (
    PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS,
    compute_prompt_budget,
    count_tokens,
)
from agents_remember.application.curation_pipeline.batching import (
    OUTPUT_TOKENS_CARD,
    BatchExecutionConfig,
    BatchModelClient,
    execute_batched_items,
)
from agents_remember.application.curation_pipeline.config import HarnessAbort, StopReason
from agents_remember.cli.paseo_host import PaseoHost
from agents_remember.cli.paseo_launch import build_launch_call
from agents_remember.errors import CurationBackendError, HostCallFailure
from agents_remember.kernel._agentic_settings_core import (
    DEFAULT_MAX_TOKENS,
    DEFAULT_SMALL_CONTEXT_MAX_TOKENS,
)
from agents_remember.kernel.agentic_settings import (
    AgenticSettings,
    CuratorProfileSettings,
    KernelCuratorPipelineSettings,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.curation_pipeline import (
    HostSeatProfileConfig,
    LLMCallRequest,
    LLMCallResult,
    OpenAICompatProfileConfig,
    stage_response_schema,
)
from agents_remember.models.host import port as hp
from agents_remember.models.role_launch import LaunchExecutionPolicy, LaunchOutcome
from curation_pipeline_test_support import _ScriptedBackend

SCRATCH_FOLDER_NAME = host_seat_scratch.SCRATCH_FOLDER_NAME
STALE_PROMPT_MAX_AGE_SECONDS = host_seat_scratch.STALE_PROMPT_MAX_AGE_SECONDS
ensure_scratch_root = host_seat_scratch.ensure_scratch_root
write_prompt_file = host_seat_scratch.write_prompt_file
JSON_ONLY_NOTE = host_seat.JSON_ONLY_NOTE


def _config(tmp_path: Path) -> McpRuntimeConfig:
    return McpRuntimeConfig(
        config_path=tmp_path / "config.json",
        coordination_root=tmp_path / "coordination",
        workspace_root=tmp_path / "workspace",
        transcript_root=tmp_path / "transcripts",
    )


def _request(call_id: str = "call-1", slice_key: str = "slice-a", **kw: Any) -> LLMCallRequest:
    defaults: dict[str, Any] = {
        "phase": "chunk",
        "system_prompt": "You curate one chunk.",
        "user_prompt": "Chunk: alpha",
    }
    return LLMCallRequest(call_id=call_id, slice_key=slice_key, **{**defaults, **kw})


def _openai_profile(**overrides: Any) -> OpenAICompatProfileConfig:
    defaults: dict[str, Any] = {
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "qwen3",
        "max_context": 32_768,
    }
    return OpenAICompatProfileConfig(**{**defaults, **overrides})


def _host_profile(**overrides: Any) -> HostSeatProfileConfig:
    # Load-independent timeout: fake host clock drives the deadline in unit tests.
    defaults: dict[str, Any] = {"harness": "claude", "max_context": 200_000, "timeout_seconds": 1.0}
    return HostSeatProfileConfig(**{**defaults, **overrides})


def _ended(text: str) -> hp.TurnRead:
    return hp.TurnRead(state="ended", text=text)


class _Seats:
    def __init__(self, host: FakeHost) -> None:
        self._host = host

    def create(self, call: Mapping[str, Any]) -> LaunchOutcome:
        self._host.created.append(dict(call))
        return LaunchOutcome(kind="created")


class FakeHost:
    """The host port as the backend sees it: real launch calls, scripted turns, archived seats."""

    def __init__(
        self, turns: list[hp.TurnRead] | None = None, reading: hp.AgentReading | None = None
    ):
        self.turns, self.reading, self.seat_reads = turns or [], reading, 0
        self.queries: list[hp.TurnQuery] = []
        self.launches: list[hp.SeatLaunch] = []
        self.created: list[dict[str, Any]] = []
        self.run_calls: list[dict[str, Any]] = []
        self.sent: list[Any] = []
        self.archived: list[str] = []
        self.launch_outcome: LaunchOutcome | None = None
        self.launch_failure: BaseException | None = None
        self.send_failure: BaseException | None = None
        self.turn_failure: BaseException | None = None

    def host_denied_tools(self, _c: McpRuntimeConfig, _p: str) -> tuple[str, ...]:
        return ("Bash",)

    def keeps_tool_copy_out(self, record: object) -> bool:
        return exclusion_keeps_copy_out(record)

    def build_launch(self, launch: hp.SeatLaunch) -> dict[str, Any]:
        self.launches.append(launch)
        return build_launch_call(launch)

    def run_launch(
        self,
        config: McpRuntimeConfig,
        call: Mapping[str, Any],
        *,
        before_create,
        confirm,
        execution=None,
    ) -> LaunchOutcome:
        assert before_create() is True
        self.run_calls.append(dict(call))
        if self.launch_failure is not None:
            raise self.launch_failure
        if self.launch_outcome is not None:
            return self.launch_outcome
        ctx = hp.SeatCreationContext(
            cast(hp.SeatCreation, _Seats(self)), True, None, execution or LaunchExecutionPolicy()
        )
        return confirm(config, dict(call), ctx)

    def read_seat(self, _c: McpRuntimeConfig, _agent_id: str) -> hp.AgentReading:
        self.seat_reads += 1
        assert self.reading is not None, "a seat read must only classify an unavailable turn"
        return self.reading

    def read_turn(self, _c: McpRuntimeConfig, query: hp.TurnQuery) -> hp.TurnRead:
        self.queries.append(query)
        if self.turn_failure is not None:
            raise self.turn_failure
        if not self.turns:
            return _ended('{"a": 1}')
        return self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]

    def send_message(self, _c: McpRuntimeConfig, send: Any) -> hp.MessageDelivery:
        self.sent.append(send)
        if self.send_failure is not None:
            raise self.send_failure
        return hp.MessageDelivery(True, True, "started", turn_id=f"turn-{len(self.sent)}")

    def archive_seat(self, _c: McpRuntimeConfig, agent_id: str, _t=None) -> hp.SeatArchiveReply:
        self.archived.append(agent_id)
        return hp.SeatArchiveReply(agent_id, True, True, False, None, "archived")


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
    opts = HostSeatOptions(
        host=cast(SeatHost, host),
        scratch_parent=scratch_parent or tmp_path / "scratch",
        sleep=lambda _s: None,
        clock=_Clock(),
        poll_seconds=0.0,
    )
    return HostSeatBackend(_config(tmp_path), profile or _host_profile(), opts)


class TestJsonExtract(unittest.TestCase):
    def test_strict_json_single_fence_and_fail_closed_diagnostics(self) -> None:
        with self.subTest("strict_json_and_think_inside_string"):
            ex = extract_json('{"doc": "a <think>tag</think> inside a string", "k": 1}')
            assert ex.valid and not ex.preparse_used
            assert ex.value == {"doc": "a <think>tag</think> inside a string", "k": 1}
        with self.subTest("single_outer_markdown_fence_via_splitlines"):
            for raw in ('```json\n{"a": 1}\n```', '```\n{\n  "a": 1\n}\n```'):
                ex = extract_json(raw)
                assert ex.valid and ex.value == {"a": 1}
                assert ex.preparse_used and ex.preparse_reason == "strip_markdown_fence"
        with self.subTest("empty_and_empty_fence_fail_closed"):
            empty, fenced_empty = extract_json("   \n"), extract_json("```json\n```")
            assert not (empty.valid or fenced_empty.valid)
            assert "Empty reply content" in (empty.error_detail or "")
            assert (fenced_empty.error_detail or "").startswith("JSONDecodeError at line")
        with self.subTest("fail_closed_rejections_with_line_col_diagnostic"):
            rejected = (
                '<think>The chunk is short.</think>\n{"a": 1}',
                'Here it is: {"a": 1} — done.',
                'Anchor [1, 517] shifted.\n{"a": 1}',
                'Here is the JSON:\n{"items": [{"id": "DPD-1"}]}\nThanks.',
                '{"a": 1,}',
                'Snippet: async () => {\nSpan [1, 3792].\n{"a": 1}',
                "{a: 1}",
                '{"a": }',
                '{"action": "update", "text": "claim [546] truncated',
                '{"items":[{"id":"DPD-Q4APMS","action":"confirm",'
                '"record":{"kind":"dependent","fields":{"document":"mcp/README.md"},'
                '"history_row":{"disposition":"changed","reason":"ok"}}]}',
                'Here: {broken {"inner": 1}}',
                '[{"inner": 1}, broken]',
                '```json\n{"a": }\n```',
                'Here:\n```json\n{"a": 1}\n```',
                '```json\n{"a": 1}\n```\n```json\n{"b": 2}\n```',
            )
            for raw in rejected:
                ex = extract_json(raw)
                d = ex.error_detail or ""
                assert (ex.valid, ex.value) == (False, None) and ", column " in d
                assert d.startswith("JSONDecodeError at line ") and "<-- HERE" in d

    def test_unclosed_nested_object_json_triggers_openai_json_retry(self) -> None:
        pad = "confirmed dependency detail " * 5
        bad = (
            '{"items":[{"id":"DPD-Q4APMS","action":"confirm",'
            '"record":{"kind":"dependent","id":"DPD-Q4APMS","fields":{"document":"mcp/README.md"},'
            f'"history_row":{{"subject":"DPD-Q4APMS","disposition":"changed","reason":"{pad}"}}}}]}}'
        )
        ex = extract_json(bad)
        d = ex.error_detail or ""
        assert (ex.valid, ex.value) == (False, None) and "<-- HERE" in d and "you opened" not in d
        assert d.startswith("JSONDecodeError at line 1, column ")
        replies = iter([bad, '{"items":[{"id":"DPD-Q4APMS","action":"confirm"}]}'])
        sent: list[dict[str, Any]] = []

        def _h(req: httpx.Request) -> httpx.Response:
            sent.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, json=_chat_body(next(replies)))

        with _mk_openai(_h, base_url="http://127.0.0.1:0/v1", model="s", max_context=64_000) as b:
            res = b.complete_json(_request("c19", "s19"))
        assert (res.ok, res.retries_used) == (True, 1)
        assert res.parsed_json == {"items": [{"id": "DPD-Q4APMS", "action": "confirm"}]}
        assert all(x.get("response_format") == {"type": "json_object"} for x in sent)
        msg = sent[1]["messages"][-1]["content"]
        assert "2-space indented multi-line JSON" in msg
        assert "JSONDecodeError at line 1, column " in msg


class TestTokenGate:
    def test_prompt_budget_follows_window_without_arbitrary_ceiling_and_refuses_too_small(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        margin = PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS
        assert (DEFAULT_MAX_TOKENS, DEFAULT_SMALL_CONTEXT_MAX_TOKENS) == (65_536, 16_384)
        assert compute_prompt_budget(32_768, 16_384) == 32_768 - 16_384 - margin
        assert compute_prompt_budget(262_144, 65_536) == 262_144 - 65_536 - margin
        assert compute_prompt_budget(1_000_000, 65_536) == 1_000_000 - 65_536 - margin
        assert compute_prompt_budget(200_000, 65_536, overhead_tokens=32_768) == (
            200_000 - 65_536 - 32_768 - margin
        )
        with pytest.raises(CurationBackendError, match="minimum"):
            compute_prompt_budget(24_000, 16_384)
        with pytest.raises(CurationBackendError, match="minimum"):
            OpenAICompatBackend(_openai_profile(model="q", max_context=24_000))
        for ctx, exp in (
            (32_768, DEFAULT_SMALL_CONTEXT_MAX_TOKENS),
            (65_536, DEFAULT_SMALL_CONTEXT_MAX_TOKENS),
            (200_000, DEFAULT_MAX_TOKENS),
            (262_144, DEFAULT_MAX_TOKENS),
        ):
            b = OpenAICompatBackend(_openai_profile(model="q", max_context=ctx))
            assert (b.default_max_tokens, b.prompt_budget()) == (exp, ctx - exp - margin)
        b262 = OpenAICompatBackend(_openai_profile(model="q", max_context=262_144))
        assert b262.prompt_budget(4_096) == 262_144 - 4_096 - margin
        seat = HostSeatBackend(
            _config(tmp_path), HostSeatProfileConfig(harness="claude", max_context=200_000)
        )
        assert seat.default_max_tokens == DEFAULT_MAX_TOKENS
        assert seat.prompt_budget() == 200_000 - DEFAULT_MAX_TOKENS - 32_768 - margin
        assert count_tokens("hello world") > 0
        monkeypatch.setattr(token_gate, "_encoding", lambda n: (_ for _ in ()).throw(OSError(n)))
        assert count_tokens("abcdefgh") == 2


def _completion_handler(seen: list[httpx.Request], body: dict[str, Any]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=body)

    return handler


class TestOpenAICompat:
    def test_a_local_server_needs_no_key_and_reports_both_cache_tiers(self) -> None:
        seen: list[httpx.Request] = []
        usage = {
            "prompt_tokens": 11,
            "completion_tokens": 4,
            "prompt_tokens_details": {"cached_tokens": 7},
        }
        openai_body = {**_chat_body('{"ok": true}'), "usage": usage}
        llama_body = {
            **_chat_body('{"ok": true}'),
            "usage": {"prompt_tokens": 11, "completion_tokens": 4},
            "timings": {"cache_n": 3},
        }
        extra = {
            "top_k": 20,
            "model": "hijacked",
            "max_tokens": 7,
            "response_format": {"type": "text"},
        }
        with _mk_openai(_completion_handler(seen, openai_body), extra_body=extra) as backend:
            result = backend.complete_json(_request(shared_prefix="SHARED"))
            overridden = backend.complete_json(_request("call-2", max_tokens=123))
        assert result.ok and overridden.ok and result.parsed_json == {"ok": True}
        assert (result.prompt_tokens, result.completion_tokens, result.cached_tokens) == (11, 4, 7)
        assert (result.finish_reason, result.retries_used) == ("stop", 0)
        payload = json.loads(seen[0].content)
        assert (payload["top_k"], payload["response_format"]) == (20, {"type": "json_object"})
        assert (payload["model"], payload["temperature"], payload["max_tokens"]) == (
            "qwen3",
            0.0,
            16_384,
        )
        assert payload["messages"][1] == {"role": "user", "content": "SHARED"}
        assert json.loads(seen[1].content)["max_tokens"] == 123
        assert "authorization" not in seen[0].headers
        with _mk_openai(_completion_handler([], llama_body)) as llama:
            assert llama.complete_json(_request()).cached_tokens == 3

    def test_the_key_is_never_printed_and_a_missing_one_fails_loud(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        key = "sk-secret-key-value-1234567890"

        def leak(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == f"Bearer {key}"
            return httpx.Response(401, text="x" * 390 + key + " tail")

        monkeypatch.setenv("AR_CURATION_TEST_KEY", key)
        with _mk_openai(leak, api_key_env="AR_CURATION_TEST_KEY") as backend:
            err = backend.complete_json(_request()).error or ""
        assert err.startswith("final_status 401:") and key[:8] not in err and "sk-" not in err
        with OpenAICompatBackend(_openai_profile(base_url="http://127.0.0.1:80x/v1")) as malformed:
            assert (malformed.complete_json(_request()).error or "").startswith("invalid_url")
        with _mk_openai(lambda _r: httpx.Response(302), api_key_env="AR_CURATION_TEST_KEY") as red:
            assert (red.complete_json(_request()).error or "").startswith("status_error 302")
        monkeypatch.delenv("AR_CURATION_TEST_KEY")
        with (
            _mk_openai(lambda _r: httpx.Response(200), api_key_env="AR_CURATION_TEST_KEY") as miss,
            pytest.raises(CurationBackendError, match="AR_CURATION_TEST_KEY"),
        ):
            miss.complete_json(_request())

    def test_a_transient_status_is_retried_then_answered(self) -> None:
        attempts: list[int] = []

        def handler(_r: httpx.Request) -> httpx.Response:
            attempts.append(1)
            if len(attempts) == 1:
                return httpx.Response(429, text="slow down")
            return httpx.Response(200, json=_chat_body('{"ok": 1}'))

        with _mk_openai(handler) as backend:
            assert (backend.complete_json(_request()).ok, len(attempts)) == (True, 2)

    def test_an_invalid_json_reply_is_repaired_with_the_exact_diagnostic(self) -> None:
        seen: list[dict[str, Any]] = []
        bodies = ['{"a": }', '{"a": 1}']

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content))
            return httpx.Response(200, json=_chat_body(bodies[len(seen) - 1]))

        with _mk_openai(handler) as backend:
            result = backend.complete_json(_request())
        assert (result.ok, result.retries_used) == (True, 1)
        assert "JSONDecodeError at line 1, column" in seen[1]["messages"][-1]["content"]

    def test_over_budget_request_fails_closed_without_sending_or_truncating(self) -> None:
        seen: list[httpx.Request] = []
        with _mk_openai(_completion_handler(seen, {}), max_tokens=16_384) as backend:
            result = backend.complete_json(_request(shared_prefix="diff line content " * 4_500))
            err = result.error or ""
            assert not result.ok and seen == [] and err.startswith("slice_overflow:")
            assert all(tok in err for tok in ("system=", "shared_prefix=", "user="))
            assert str(backend.prompt_budget()) in err
            assert backend.profile_fingerprint()["sha256"] in err


def _mk_openai(handler: Any, **profile_kw: Any) -> OpenAICompatBackend:
    return OpenAICompatBackend(
        _openai_profile(**profile_kw),
        transport=httpx.MockTransport(handler),
        sleep=lambda _s: None,
    )


def _probe_prof(mode: str) -> CuratorProfileSettings:
    return CuratorProfileSettings(
        kind="openai_compatible",
        base_url="http://127.0.0.1:8080/v1",
        model="qwen3",
        max_context=32_768,
        structured_output=mode,
    )


def _chat_body(
    content: str | None, *, finish_reason: str = "stop", **msg_extra: Any
) -> dict[str, Any]:
    return {
        "choices": [{"message": {"content": content, **msg_extra}, "finish_reason": finish_reason}]
    }


def _fmt_type(req: httpx.Request) -> str | None:
    fmt = json.loads(req.content).get("response_format")
    return fmt.get("type") if isinstance(fmt, dict) else None


def _chat_json(content: str | None, **kw: Any) -> str:
    return json.dumps(_chat_body(content, **kw))


def _batch_cfg() -> BatchExecutionConfig:
    return BatchExecutionConfig(
        "stage2a_invariants",
        lambda xs: json.dumps(list(xs)),
        OUTPUT_TOKENS_CARD,
        use_shared_prefix=False,
    )


class TestOpenAICompatStructuredIO(unittest.TestCase):
    def _check_structured_and_fallback(self, schema: dict[str, Any]) -> None:
        with self.subTest("response_format_modes_and_expect_json_false"):
            s_fmt = {
                "type": "json_schema",
                "json_schema": {"name": "stage2a_invariants", "strict": False, "schema": schema},
            }
            cases = (
                ("json_schema", True, s_fmt),
                ("json_object", True, {"type": "json_object"}),
                ("none", True, None),
                ("json_schema", False, None),
            )
            for mode, exp_j, exp_fmt in cases:
                seen: list[httpx.Request] = []
                body = _chat_body('{"items":[{"id":"A"}]}' if exp_j else "plain text")
                with _mk_openai(_completion_handler(seen, body), structured_output=mode) as b:
                    req = _request(
                        phase="stage2a_invariants", expect_json=exp_j, response_schema=schema
                    )
                    assert b.complete_json(req).ok
                assert json.loads(seen[0].content).get("response_format") == exp_fmt

        with self.subTest("http_400_fallback_cached_and_double_400_preserves_mode"):
            sent: list[str | None] = []

            def fb(req: httpx.Request) -> httpx.Response:
                k = _fmt_type(req)
                sent.append(k)
                if k == "json_schema":
                    return httpx.Response(400, text="no schema")
                return httpx.Response(200, json=_chat_body('{"ok":1}'))

            with _mk_openai(fb, structured_output="json_schema") as b:
                r1 = b.complete_json(_request("c1", response_schema=schema))
                r2 = b.complete_json(_request("c2", response_schema=schema))
                assert b.effective_structured_output == "json_object"
            assert r1.ok and r2.ok and sent == ["json_schema", "json_object", "json_object"]

            for init_m, exp_seq in (
                ("json_schema", ["json_schema", "json_object", "json_schema", "json_object"]),
                ("json_object", ["json_object", "json_object"]),
            ):
                seq: list[str | None] = []

                def rej(req: httpx.Request, out: list[str | None] = seq) -> httpx.Response:
                    out.append(_fmt_type(req))
                    return httpx.Response(400, text="structured output rejected")

                with _mk_openai(rej, structured_output=init_m) as b:
                    failed = b.complete_json(_request("c3", response_schema=schema))
                    assert b.effective_structured_output == init_m
                    b.complete_json(_request("c4", response_schema=schema))
                assert not failed.ok and (failed.error or "").startswith("final_status 400:")
                assert seq == exp_seq

    def _check_unverified_fallback_and_budget_guards(self, schema: dict[str, Any]) -> None:
        with self.subTest("unverified_fallback_completions_never_downgrade_mode"):
            unusable = (
                ("http_204", httpx.Response(204), 2, "response_not_json"),
                (
                    "reasoning_exhausted",
                    httpx.Response(
                        200, json=_chat_body("", finish_reason="length", reasoning_content="deep")
                    ),
                    2,
                    "reasoning_exhausted_tokens",
                ),
                ("empty_content", httpx.Response(200, json=_chat_body("")), 0, "json_invalid"),
                ("malformed_json", httpx.Response(200, json=_chat_body("{bad")), 0, "json_invalid"),
            )
            for label, bad_resp, max_retries, exp_err in unusable:
                fmts: list[str | None] = []

                def _h(
                    req: httpx.Request,
                    out: list[str | None] = fmts,
                    resp: httpx.Response = bad_resp,
                ) -> httpx.Response:
                    out.append(_fmt_type(req))
                    if len(out) == 1:
                        return httpx.Response(
                            400, json={"error": {"message": "unsupported json_schema"}}
                        )
                    if len(out) == 2:
                        return resp
                    return httpx.Response(200, json=_chat_body('{"items":[]}'))

                with _mk_openai(_h, structured_output="json_schema") as b:
                    r1 = b.complete_json(
                        _request("f1", response_schema=schema, max_json_retries=max_retries)
                    )
                    assert (r1.ok, r1.error) == (False, exp_err), label
                    assert b.effective_structured_output == "json_schema", label
                    r2 = b.complete_json(_request("f2", response_schema=schema))
                    assert r2.ok and b.effective_structured_output == "json_schema", label
                assert fmts == ["json_schema", "json_object", "json_schema"], label

        with self.subTest("repair_budget_guard_and_context_length_400_preserves_schema"):
            sent_tok: list[int] = []

            def overshot(req: httpx.Request) -> httpx.Response:
                msgs = json.loads(req.content)["messages"]
                sent_tok.append(sum(count_tokens(m["content"]) for m in msgs))
                return httpx.Response(200, json=_chat_body("bad " * 10_000))

            with _mk_openai(overshot) as b:
                rep = b.complete_json(_request(user_prompt="prompt " * 8_000))
                assert (rep.ok, rep.error, len(sent_tok)) == (False, "prompt_budget_exceeded", 1)
                assert sent_tok[0] <= b.prompt_budget()

            fmts_ctx: list[str | None] = []
            it_resp = iter(
                [
                    httpx.Response(400, json={"error": {"code": "context_length_exceeded"}}),
                    httpx.Response(200, json=_chat_body('{"items":[{"id":"A"}]}')),
                    httpx.Response(200, json=_chat_body('{"items":[{"id":"B"}]}')),
                ]
            )

            def ctx_over(req: httpx.Request) -> httpx.Response:
                fmts_ctx.append(_fmt_type(req))
                return next(it_resp)

            with _mk_openai(ctx_over, structured_output="json_schema") as b:
                cli = BatchModelClient(backend=b, system_prompt="sys")
                res = execute_batched_items(cli, [{"id": "A"}, {"id": "B"}], _batch_cfg())
                assert b.effective_structured_output == "json_schema"
            assert fmts_ctx == ["json_schema"] * 3 and [it["id"] for it, _, _ in res] == ["A", "B"]
            assert cli.telemetry.batch_halvings == 1
            assert [c.ok for c in cli.calls] == [False, True, True]

    def _check_reasoning_and_exhaustion(self) -> None:
        with self.subTest("provider_reasoning_stays_telemetry_only_for_both_aliases"):
            for alias in ("reasoning_content", "reasoning"):
                marker = f"TELEMETRY_MARKER via {alias} {{unbalanced"
                for body_txt, exp in (
                    ('{"items":[{"id":"INV-1"}],"reasoning":"authored"}', "authored"),
                    ('{"items":[{"id":"INV-1"}]}', ""),
                ):
                    with _mk_openai(
                        _completion_handler([], _chat_body(body_txt, **{alias: marker}))
                    ) as b:
                        rec = BatchModelClient(backend=b, system_prompt="sys").call_json(
                            phase="stage2a_invariants",
                            slice_label="s1",
                            user_prompt="items",
                            use_shared_prefix=False,
                        )
                    assert rec.parsed_json["items"] == [{"id": "INV-1"}]
                    assert (rec.reasoning_text, rec.reasoning_chars) == (exp, len(marker))
                    doc = rec.to_document()
                    assert doc["reasoningChars"] == len(marker)
                    assert "TELEMETRY_MARKER" not in rec.reasoning_text + json.dumps(doc)

        with self.subTest("reasoning_exhausted_tokens_empty_content_and_strata_502"):
            for c_val, rk in (
                ("", "reasoning_content"),
                (None, "reasoning"),
                ("  \n", "reasoning_content"),
            ):
                calls: list[int] = []
                body = _chat_body(c_val, finish_reason="length", **{rk: "long thought"})
                with _mk_openai(
                    lambda _r, b=body, cs=calls: (cs.append(1), httpx.Response(200, json=b))[1]
                ) as b:
                    res = b.complete_json(_request())
                assert not res.ok and res.error == "reasoning_exhausted_tokens"
                assert (res.finish_reason, res.reasoning_chars, len(calls)) == ("length", 12, 1)
            sc: list[int] = []
            se = {"error": {"code": "structured_output_failed", "message": "finish_reason=length"}}
            with _mk_openai(lambda _r: (sc.append(1), httpx.Response(502, json=se))[1]) as b:
                r502 = b.complete_json(_request())
            assert not r502.ok and r502.error == "reasoning_exhausted_tokens"
            assert (r502.finish_reason, len(sc)) == ("length", 1)
            j502_msgs: list[list[dict[str, str]]] = []
            jerr = {
                "error": {
                    "code": "structured_output_failed",
                    "message": "model did not return valid JSON: Expecting ',' delimiter",
                }
            }

            def _h502(req: httpx.Request) -> httpx.Response:
                j502_msgs.append(json.loads(req.content)["messages"])
                if len(j502_msgs) == 1:
                    return httpx.Response(502, json=jerr)
                return httpx.Response(200, json=_chat_body('{"ok": true}'))

            with _mk_openai(_h502) as b:
                rj = b.complete_json(_request())
            assert (rj.ok, rj.retries_used, len(j502_msgs)) == (True, 1, 2)
            assert "Expecting ',' delimiter" in j502_msgs[1][-1]["content"]

    def _check_preflight_probe(self) -> None:
        ok_body, prof_s = _chat_json('{"ok": true}'), _probe_prof("json_schema")
        probe = probe_openai_structured_output
        with self.subTest("probe_openai_structured_output_validation_fallback_and_redaction"):
            ok = probe("local", prof_s, http_post=lambda *_a: (200, ok_body))
            assert (ok["ok"], ok["effective"], ok["probed"]) == (True, "json_schema", True)
            fb_m, fl_m = [], []

            def _fb(_u: str, _h: dict[str, str], p: dict[str, Any], _t: float) -> tuple[int, str]:
                k = p["response_format"]["type"]
                fb_m.append(k)
                return (400, "no schema") if k == "json_schema" else (200, ok_body)

            fb = probe("local", prof_s, http_post=_fb)
            assert fb_m == ["json_schema", "json_object"] and fb["ok"]
            assert (fb["effective"], fb["fallback"]) == ("json_object", "json_schema->json_object")
            fl = probe(
                "local",
                prof_s,
                http_post=lambda _u, _h, p, _t: (
                    fl_m.append(p["response_format"]["type"]),
                    (400, "structured output unsupported"),
                )[1],
            )
            assert fl_m == ["json_schema", "json_object"] and not fl["ok"]
            assert (fl["reason"], fl["statusCode"]) == ("structured_output_unsupported", 400)
            bad = (
                ((204, ""), "invalid_structured_response"),
                ((200, '{"ok": true}'), "invalid_structured_response"),
                ((200, _chat_json("")), "invalid_structured_response"),
                ((200, _chat_json("{broken")), "invalid_structured_response"),
                (
                    (200, _chat_json("", finish_reason="length", reasoning_content="x")),
                    "reasoning_exhausted_tokens",
                ),
            )
            for rep, exp_r in bad:
                out = probe("local", prof_s, http_post=lambda _u, _h, _p, _t, r=rep: r)
                assert (out["ok"], out["reason"]) == (False, exp_r)
            secret, body_403 = "SYNTHETIC_SEPARATOR", "x" * 191 + "SYNTHETIC_SEPARATOR"
            kp = replace(prof_s, api_key_env="AR_PREFLIGHT_REDACT_KEY")
            with (
                patch.dict(os.environ, {"AR_PREFLIGHT_REDACT_KEY": secret}),
                patch.object(httpx.Client, "post", return_value=httpx.Response(403, text=body_403)),
                patch.object(httpx.Client, "get", return_value=httpx.Response(403, text=body_403)),
            ):
                ps, pe = probe("local", kp), _probe_openai_endpoint(kp)
            for out in (ps, pe):
                d = out["detail"]
                assert not out["ok"] and "SYNTHETIC" not in d and "SEPARATOR" not in d
                assert "[REDACTED" in d
            with patch.dict(os.environ, {"AR_PREFLIGHT_REDACT_KEY": secret}):
                unr = probe(
                    "local",
                    kp,
                    http_post=lambda *_a: (_ for _ in ()).throw(OSError(f"down {secret}")),
                )
            assert not unr["ok"] and unr["reason"] == "unreachable" and secret not in unr["detail"]
            nr = probe(
                "local",
                _probe_prof("none"),
                http_post=lambda *_a: (_ for _ in ()).throw(AssertionError("no")),
            )
            assert (nr["ok"], nr["effective"], nr["probed"]) == (True, "none", False)
            with self.assertRaises(CurationBackendError):
                probe("local", _probe_prof("prose"))

    def _check_preflight_probe_shapes_and_redaction(self) -> None:
        probe = probe_openai_structured_output
        secret = "SYNTHETIC_SEPARATOR"
        prof_s = replace(_probe_prof("json_schema"), api_key_env="AR_PREFLIGHT_REDACT_KEY")
        bad_secret_content = "!" * 71 + secret
        with (
            self.subTest("probe_validates_ok_true_shape_and_redacts_before_excerpt_in_both_modes"),
            patch.dict(os.environ, {"AR_PREFLIGHT_REDACT_KEY": secret}),
        ):
            cases = (
                ("{}", False),
                ('{"ok":"no"}', False),
                ('{"ok":false}', False),
                ('{"ok":1}', False),
                ('{"ok":true}', True),
                (bad_secret_content, False),
            )
            for via_fallback in (False, True):
                for content, exp_ok in cases:
                    seen: list[str] = []

                    def _post(
                        _u: str,
                        _h: dict[str, str],
                        p: dict[str, Any],
                        _t: float,
                        c: str = content,
                        fb: bool = via_fallback,
                        out: list[str] = seen,
                    ) -> tuple[int, str]:
                        k = p["response_format"]["type"]
                        out.append(k)
                        if fb and k == "json_schema":
                            return (400, '{"error":{"message":"unsupported json_schema"}}')
                        return (200, _chat_json(c))

                    res = probe("local", prof_s, http_post=_post)
                    exp_seen = ["json_schema", "json_object"] if via_fallback else ["json_schema"]
                    assert seen == exp_seen
                    assert res["ok"] is exp_ok, (via_fallback, content, res)
                    if exp_ok:
                        assert res["effective"] == (
                            "json_object" if via_fallback else "json_schema"
                        )
                    else:
                        assert res["reason"] == "invalid_structured_response"
                        detail = str(res.get("detail") or "")
                        assert "SYNTHETIC" not in detail and "SEPARATOR" not in detail
                        if content == bad_secret_content:
                            assert "[REDACTED" in detail

    def _check_preflight_probe_400_classification(self) -> None:
        probe = probe_openai_structured_output
        with self.subTest("probe_400_context_overflow_and_non_schema_never_fallback"):
            ctx_bodies = (
                '{"error":{"code":"context_length_exceeded","message":"maximum context length"}}',
                '{"error":{"code":"context_length_exceeded","message":"json_schema too long"}}',
            )
            for body in ctx_bodies:
                seen_ctx: list[str] = []
                out = probe(
                    "local",
                    _probe_prof("json_schema"),
                    http_post=lambda _u, _h, p, _t, b=body, s=seen_ctx: (
                        s.append(p["response_format"]["type"]),
                        (400, b),
                    )[1],
                )
                assert seen_ctx == ["json_schema"]
                assert (out["ok"], out["reason"], out["statusCode"]) == (
                    False,
                    "prompt_budget_exceeded",
                    400,
                )
            ctx_obj = probe(
                "local",
                _probe_prof("json_object"),
                http_post=lambda *_a: (400, ctx_bodies[0]),
            )
            assert (ctx_obj["ok"], ctx_obj["reason"], ctx_obj["statusCode"]) == (
                False,
                "prompt_budget_exceeded",
                400,
            )
            seen_other: list[str] = []
            other = probe(
                "local",
                _probe_prof("json_schema"),
                http_post=lambda _u, _h, p, _t: (
                    seen_other.append(p["response_format"]["type"]),
                    (400, '{"error":{"message":"invalid model"}}'),
                )[1],
            )
            assert seen_other == ["json_schema"] and not other["ok"] and other["statusCode"] == 400

    def _check_non_object_fallback_preserves_schema(self) -> None:
        with self.subTest("non_object_fallback_replies_never_cache_json_object"):
            cases = (
                ("[]", "list", "json_schema", ["json_schema", "json_object", "json_schema"]),
                ("null", "NoneType", "json_schema", ["json_schema", "json_object", "json_schema"]),
                (
                    '{"items": []}',
                    None,
                    "json_object",
                    ["json_schema", "json_object", "json_object"],
                ),
            )
            for content, bad_type, exp_mode, exp_formats in cases:
                formats: list[str | None] = []

                def _handler(
                    req: httpx.Request,
                    out: list[str | None] = formats,
                    body_text: str = content,
                ) -> httpx.Response:
                    out.append(_fmt_type(req))
                    if len(out) == 1:
                        return httpx.Response(
                            400, json={"error": {"message": "unsupported json_schema"}}
                        )
                    reply = body_text if len(out) == 2 else '{"items": []}'
                    return httpx.Response(200, json=_chat_body(reply))

                with _mk_openai(_handler, structured_output="json_schema") as model:
                    client = BatchModelClient(backend=model, system_prompt="sys")
                    if bad_type is not None:
                        with self.assertRaises(HarnessAbort) as ctx:
                            client.call_json(
                                phase="stage2a_invariants",
                                slice_label="0",
                                user_prompt="JSON",
                                use_shared_prefix=False,
                            )
                        assert ctx.exception.stop_reason is StopReason.LLM_SCHEMA_INVALID
                        assert (
                            f"expected top-level JSON object, got {bad_type}"
                            in ctx.exception.detail
                        )
                    else:
                        first = client.call_json(
                            phase="stage2a_invariants",
                            slice_label="0",
                            user_prompt="JSON",
                            use_shared_prefix=False,
                        )
                        assert first.ok
                    assert model.effective_structured_output == exp_mode, content
                    second = client.call_json(
                        phase="stage2a_invariants",
                        slice_label="1",
                        user_prompt="JSON",
                        use_shared_prefix=False,
                    )
                    assert second.ok and model.effective_structured_output == exp_mode, content
                assert formats == exp_formats, content

    def test_structured_output_fallback_reasoning_and_preflight(self) -> None:
        schema = stage_response_schema("stage2a_invariants")
        self._check_structured_and_fallback(schema)
        self._check_unverified_fallback_and_budget_guards(schema)
        self._check_non_object_fallback_preserves_schema()
        self._check_reasoning_and_exhaustion()
        self._check_preflight_probe()
        self._check_preflight_probe_shapes_and_redaction()
        self._check_preflight_probe_400_classification()

    def _check_singleton_retry_bounds(
        self,
        cfg: BatchExecutionConfig,
        ex: LLMCallResult,
        ok_a: dict[str, Any],
    ) -> None:
        def _cli(replies: list[Any]) -> tuple[_ScriptedBackend, BatchModelClient]:
            be = _ScriptedBackend(replies)
            return be, BatchModelClient(backend=be, system_prompt="sys")

        with self.subTest("single_item_unified_retry_budget_across_mixed_failures"):
            be, cli = _cli([ex, ok_a])
            res = execute_batched_items(cli, [{"id": "A"}], cfg)
            assert ([it["id"] for it, _, _ in res], cli.telemetry.item_reasks) == (["A"], 1)
            assert "RETRY AFTER REASONING TOKEN EXHAUSTION" in be.requests[1].user_prompt
            ex_be, ex_cli = _cli([ex, ex])
            with self.assertRaises(HarnessAbort) as ctx:
                execute_batched_items(ex_cli, [{"id": "A"}], cfg)
            assert ctx.exception.stop_reason is StopReason.SLICE_OVERFLOW
            assert ctx.exception.overflow_kind is None
            assert (len(ex_be.requests), ex_cli.telemetry.item_reasks) == (2, 1)
            mx_be, mx_cli = _cli([ex, {"items": []}, ok_a])
            with self.assertRaises(HarnessAbort) as mctx:
                execute_batched_items(mx_cli, [{"id": "A"}], cfg)
            assert mctx.exception.stop_reason is StopReason.LLM_SCHEMA_INVALID
            assert (len(mx_be.requests), mx_cli.telemetry.item_reasks, len(mx_cli.calls)) == (
                2,
                1,
                2,
            )

        with self.subTest("single_item_non_reasoning_overflow_fails_closed"):
            ov_be, ov_cli = _cli([LLMCallResult(ok=False, error="slice_overflow: big")])
            with self.assertRaises(HarnessAbort) as ctx:
                execute_batched_items(ov_cli, [{"id": "A"}], cfg)
            t = ov_cli.telemetry
            assert ctx.exception.stop_reason is StopReason.SLICE_OVERFLOW
            assert (len(ov_be.requests), t.item_reasks, t.batch_halvings) == (1, 0, 0)

    def _check_nested_reask_overflow_containment(
        self,
        cfg: BatchExecutionConfig,
        ex: LLMCallResult,
        ok_a: dict[str, Any],
        ok_b: dict[str, Any],
    ) -> None:
        def _cli(replies: list[Any]) -> tuple[_ScriptedBackend, BatchModelClient]:
            be = _ScriptedBackend(replies)
            return be, BatchModelClient(backend=be, system_prompt="sys")

        with self.subTest("nested_reask_overflow_never_restarts_parent_batch"):
            for overflow_reply in (ex, LLMCallResult(ok=False, error="prompt_budget_exceeded")):
                be, cli = _cli([ok_a, overflow_reply, ok_a, ok_b])
                with self.assertRaises(HarnessAbort) as ctx:
                    execute_batched_items(cli, [{"id": "A"}, {"id": "B"}], cfg)
                assert ctx.exception.stop_reason is StopReason.SLICE_OVERFLOW
                assert ctx.exception.overflow_kind is None
                assert [(r.call_id, r.slice_key) for r in be.requests] == [
                    ("call-0001", "stage2a_invariants:batch1_of_1"),
                    ("call-0002", "stage2a_invariants_reask:B"),
                ]
                assert len(cli.calls) == 2
                assert (cli.telemetry.item_reasks, cli.telemetry.batch_halvings) == (1, 0)

        with self.subTest("partial_batch_preserves_initial_origin_and_reasks_only_missing_item"):
            be, cli = _cli([ok_a, ok_b])
            res = execute_batched_items(cli, [{"id": "A"}, {"id": "B"}], cfg)
            assert [(it["id"], ans["id"], call.call_id) for it, ans, call in res] == [
                ("A", "A", "call-0001"),
                ("B", "B", "call-0002"),
            ]
            assert (len(be.requests), cli.telemetry.item_reasks, cli.telemetry.batch_halvings) == (
                2,
                1,
                0,
            )

    def test_execute_batched_items_recursive_halving_and_single_item_bounds(self) -> None:
        cfg = _batch_cfg()
        ok_a, ok_b = {"items": [{"id": "A", "ok": True}]}, {"items": [{"id": "B", "ok": True}]}
        ex = LLMCallResult(
            ok=False,
            error="reasoning_exhausted_tokens",
            finish_reason="length",
            reasoning_content="t",
        )

        def _cli(replies: list[Any]) -> tuple[_ScriptedBackend, BatchModelClient]:
            be = _ScriptedBackend(replies)
            return be, BatchModelClient(backend=be, system_prompt="sys")

        with self.subTest("halves_recursively_on_slice_overflow"):
            ov4 = LLMCallResult(ok=False, error="slice_overflow: 4")
            ov2 = LLMCallResult(ok=False, error="slice_overflow: 2")
            _, cli = _cli([ov4, ov2, ok_a, ok_b, {"items": [{"id": "C"}, {"id": "D"}]}])
            res = execute_batched_items(cli, [{"id": x} for x in "ABCD"], cfg)
            assert [it["id"] for it, _, _ in res] == ["A", "B", "C", "D"]
            t = cli.telemetry
            assert (t.batch_halvings, t.slice_overflows, len(cli.calls)) == (2, 2, 5)

        with self.subTest("halves_with_distinct_monotonic_call_ids_and_complete_telemetry"):
            le = LLMCallResult(
                ok=False, error="json_invalid", finish_reason="length", json_error_detail="cut"
            )
            for first_err, exp_r in ((ex, 1), (le, 0)):
                be, cli = _cli([first_err, ok_a, ok_b])
                res = execute_batched_items(cli, [{"id": "A"}, {"id": "B"}], cfg)
                ids = ["call-0001", "call-0002", "call-0003"]
                assert [it["id"] for it, _, _ in res] == ["A", "B"]
                assert (cli.telemetry.batch_halvings, cli.telemetry.reasoning_exhaustions) == (
                    1,
                    exp_r,
                )
                assert [r.call_id for r in be.requests] == ids == [c.call_id for c in cli.calls]
                assert [c.ok for c in cli.calls] == [False, True, True]
                assert not cli.calls[0].to_dict()["ok"] and all(c.ok for _, _, c in res)

        with self.subTest("stop_reply_with_length_in_error_excerpt_never_halves"):
            spur = LLMCallResult(
                ok=False,
                error="json_invalid",
                json_error_detail="...finish_reason=length...",
                finish_reason="stop",
            )
            be, cli = _cli([spur, ok_a, ok_b])
            with self.assertRaises(HarnessAbort) as ctx:
                execute_batched_items(cli, [{"id": "A"}, {"id": "B"}], cfg)
            assert ctx.exception.stop_reason is StopReason.LLM_SCHEMA_INVALID
            assert ctx.exception.overflow_kind is None
            assert (len(be.requests), cli.telemetry.batch_halvings) == (1, 0)

        self._check_singleton_retry_bounds(cfg, ex, ok_a)
        self._check_nested_reask_overflow_containment(cfg, ex, ok_a, ok_b)


class TestHostSeat:
    def test_a_reply_is_parsed_and_the_seat_is_archived_on_close(self, tmp_path: Path) -> None:
        host = FakeHost([_ended('{"aligned": true}')])
        backend = _seat_backend(tmp_path, host)
        result = backend.complete_json(_request())
        agent_id, folder = host.launches[0].agent_id, Path(host.launches[0].placement.folder)
        assert result.ok and result.parsed_json == {"aligned": True} and host.seat_reads == 0
        assert folder.is_dir() and folder.name == SCRATCH_FOLDER_NAME
        assert stat.S_IMODE(os.lstat(folder).st_mode) == 0o700 and list(folder.iterdir()) == []
        backend.close()
        assert host.archived == [agent_id] and folder.is_dir() and list(folder.iterdir()) == []

        worktree = tmp_path / "worktree"
        worktree.mkdir()
        opts = HostSeatOptions(
            host=cast(SeatHost, FakeHost([_ended('{"a": 1}')])),
            scratch_parent=worktree,
            forbidden_roots=(worktree,),
            clock=_Clock(),
        )
        refused = HostSeatBackend(_config(tmp_path), _host_profile(), opts)
        with pytest.raises(CurationBackendError, match="outside every code and memory worktree"):
            refused.complete_json(_request())
        assert not (worktree / SCRATCH_FOLDER_NAME).exists()

    def test_the_first_prompt_is_a_sent_turn_and_every_turn_reads_its_own_id(
        self, tmp_path: Path
    ) -> None:
        host = FakeHost([hp.TurnRead(state="running", turn_id="turn-9"), _ended('{"a": 1}')])
        backend = _seat_backend(tmp_path, host, profile=_host_profile(reuse_session=True))
        first = backend.complete_json(_request("call-1", "slice-a"))
        second = backend.complete_json(_request("call-2", "slice-b"))
        backend.close()
        assert (first.ok, second.ok) == (True, True)
        assert host.launches[0].prompt is None and host.sent[0].text == "Chunk: alpha"
        assert (host.queries[0].message_id, host.queries[0].wait_ms) == ("call-1-turn-1", 1_000)
        # The running answer's own turn id is followed by the next read.
        assert host.queries[1].turn_id == "turn-9" and len(host.launches) == 1
        assert {q.message_id for q in host.queries} == {"call-1-turn-1", "call-2-turn-2"}

    def test_a_distinct_slice_gets_a_fresh_seat_when_reuse_is_disabled(
        self, tmp_path: Path
    ) -> None:
        host = FakeHost([_ended('{"a": 1}'), _ended('{"b": 2}')])
        backend = _seat_backend(tmp_path, host, profile=_host_profile(reuse_session=False))
        backend.complete_json(_request("call-1", "slice-a"))
        first_folder = Path(host.launches[0].placement.folder)
        backend.complete_json(_request("call-2", "slice-b"))
        second_folder = Path(host.launches[1].placement.folder)
        backend.close()
        assert len(host.launches) == 2
        assert host.launches[0].agent_id != host.launches[1].agent_id
        assert host.launches[0].agent_id in host.archived
        assert second_folder == first_folder and second_folder.is_dir()

    def test_reuse_session_deduplicates_prefix_tracks_dual_tokens_and_rotates(
        self, tmp_path: Path
    ) -> None:
        host = FakeHost([_ended('{"t": 1}'), _ended('{"t": 2}'), _ended('{"t": 3}')])
        # Window=48_000, overhead=1_024, max_tokens=8_192 -> rotate_threshold=14_208
        prof = _host_profile(
            max_context=48_000, max_tokens=8_192, harness_overhead_tokens=1_024, reuse_session=True
        )
        backend = _seat_backend(tmp_path, host, profile=prof)
        shared = "SHARED_PREFIX_TOKEN " * 800
        r1 = backend.complete_json(_request("c1", "s1", shared_prefix=shared))
        ret1, bill1 = backend.retained_tokens, backend.billed_tokens
        r2 = backend.complete_json(_request("c2", "s2", shared_prefix=shared))
        ret2, bill2 = backend.retained_tokens, backend.billed_tokens
        assert (r1.ok, r2.ok) == (True, True) and len(host.launches) == 1
        assert "SHARED_PREFIX_TOKEN" in host.sent[0].text
        assert "SHARED_PREFIX_TOKEN" not in host.sent[1].text
        assert host.sent[1].text.startswith("Use the LEAF SHARED CONTEXT provided in Turn 1.\n\n")
        # Turn 1 bills retained + overhead; Turn 2 bills full retained window + overhead (cumulative).
        assert bill1 == ret1 + prof.harness_overhead_tokens
        assert ret2 - ret1 < count_tokens(shared)
        assert bill2 == bill1 + ret2 + prof.harness_overhead_tokens
        assert backend.peak_retained_tokens == ret2
        assert backend.session_telemetry() == {
            "retainedTokens": ret2,
            "peakRetainedTokens": ret2,
            "billedTokens": bill2,
            "seatRotations": 0,
        }
        # Turn 3 pushes retained + next_turn_est past rotate_threshold -> proactive rotation!
        r3 = backend.complete_json(
            _request("c3", "s3", shared_prefix=shared, user_prompt="extra context item " * 4_500)
        )
        backend.close()
        assert r3.ok and len(host.launches) == 2 and backend.seat_rotations == 1
        assert (
            host.launches[0].agent_id in host.archived
            and "SHARED_PREFIX_TOKEN" in host.sent[2].text
        )

    def test_mid_leaf_later_turn_on_reused_seat_rotates_and_resends_prefix(
        self, tmp_path: Path
    ) -> None:
        host = FakeHost(
            [
                _ended('{"t": 1}'),
                hp.TurnRead(state="ended", later_turn=True, reason="newer"),
                _ended('{"t": 2}'),
            ]
        )
        backend = _seat_backend(
            tmp_path, host, profile=_host_profile(max_context=120_000, reuse_session=True)
        )
        shared = "PREFIX_FOR_LATER_TURN " * 50
        r1 = backend.complete_json(_request("c1", "s1", shared_prefix=shared))
        r2 = backend.complete_json(_request("c2", "s2", shared_prefix=shared))
        backend.close()
        assert (r1.ok, r2.ok, len(host.launches), backend.seat_rotations) == (True, True, 2, 1)
        assert "PREFIX_FOR_LATER_TURN" in host.sent[-1].text

    def test_mid_leaf_unavailable_on_reused_seat_rotates_and_resends_prefix(
        self, tmp_path: Path
    ) -> None:
        turns = [
            _ended('{"t": 1}'),
            hp.TurnRead(state="unavailable", reason="lost"),
            _ended('{"t": 2}'),
        ]
        host = FakeHost(turns, reading=hp.AgentReading(lifecycle="closed"))
        backend = _seat_backend(tmp_path, host)
        first = backend.complete_json(_request("c1", "s1", shared_prefix="PREFIX_BODY"))
        second = backend.complete_json(_request("c2", "s2", shared_prefix="PREFIX_BODY"))
        backend.close()
        assert first.ok and second.ok and len(host.launches) == 2 and backend.seat_rotations == 1
        assert host.launches[0].agent_id in host.archived
        assert "PREFIX_BODY" in host.sent[0].text and "PREFIX_BODY" not in host.sent[1].text
        assert "PREFIX_BODY" in host.sent[2].text

    def test_the_launch_carries_the_real_exclusion_record_and_a_codex_seat_is_refused(
        self, tmp_path: Path
    ) -> None:
        host = FakeHost([_ended('{"a": 1}')])
        _seat_backend(tmp_path, host).complete_json(_request())
        launch = host.launches[0]
        assert launch.tool_server is None
        assert launch.host_denied_tools == ("Bash", CLAUDE_OTHER_SERVER_RULE)
        call = PaseoHost().build_launch(launch)
        record = call["serverExclusion"]
        assert record["mode"] == EXCLUSION_MODE_CLAUDE and exclusion_keeps_copy_out(record)
        assert call["agent"]["providerOptions"]["disallowedTools"] == [
            "Bash",
            CLAUDE_OTHER_SERVER_RULE,
        ]
        assert "mcpServers" not in call["agent"] and "prompt" not in call["agent"]
        assert host.run_calls[0]["serverExclusion"] == record
        ordinary = PaseoHost().build_launch(
            replace(
                launch,
                agent_id="ordinary-agent",
                request_id="ordinary-request",
                title="ordinary",
                labels={},
                placement=hp.WorkspacePlacement(folder=str(tmp_path)),
                choices=hp.SeatChoices(),
                host_denied_tools=("Bash",),
            )
        )
        assert "serverExclusion" not in ordinary
        assert CLAUDE_OTHER_SERVER_RULE not in (
            ordinary["agent"].get("providerOptions", {}).get("disallowedTools", [])
        )
        codex_host = FakeHost([_ended('{"a": 1}')])
        codex = _seat_backend(
            tmp_path / "codex", codex_host, profile=_host_profile(harness="codex")
        )
        res = codex.complete_json(_request())
        assert (res.ok, res.error, codex_host.run_calls) == (False, "tool_copy_not_excluded", [])

    def test_every_launch_has_a_fresh_hyphenated_identity(self, tmp_path: Path) -> None:
        h1, h2 = FakeHost([_ended('{"a": 1}')]), FakeHost([_ended('{"a": 1}')])
        first, other = _seat_backend(tmp_path / "one", h1), _seat_backend(tmp_path / "two", h2)
        first.complete_json(_request())
        other.complete_json(_request())
        l1, l2 = h1.launches[0], h2.launches[0]
        uuid_re = re.compile(
            r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
        )
        assert all(uuid_re.match(v) for v in (l1.agent_id, l1.request_id))
        assert l1.agent_id != l2.agent_id and l1.request_id != l2.request_id
        assert l1.recovery_note == f"You curate one chunk.\n\n{JSON_ONLY_NOTE}"
        first.close()
        other.close()

    def test_a_permission_a_failed_turn_and_a_dead_seat_fail_closed(self, tmp_path: Path) -> None:
        perm_host = FakeHost([hp.TurnRead(state="permission", permission="Bash")])
        perm = _seat_backend(tmp_path / "permission", perm_host)
        refused = perm.complete_json(_request())
        perm.close()
        assert (refused.ok, refused.error) == (False, "permission_refused")
        assert refused.tool_calls_detected and refused.finish_reason == "permission_refused"
        assert perm_host.archived == [perm_host.launches[0].agent_id]

        unavail = hp.TurnRead(state="unavailable", reason="gone")
        failed = hp.TurnRead(state="ended", outcome="failed")
        unreach = hp.AgentReading(reachable=False, unreachable_reason="daemon down")
        for sub, turn, reading, err, reads in (
            ("failed", failed, None, "seat_turn_failed: failed", 0),
            ("archived", unavail, hp.AgentReading(archived=True), "seat_archived", 1),
            ("unreachable", unavail, unreach, "seat_unreachable:daemon down", 1),
            ("error", unavail, hp.AgentReading(lifecycle="error"), "seat_error:error", 1),
        ):
            h = FakeHost([turn], reading)
            assert _seat_backend(tmp_path / sub, h).complete_json(_request()).error == err
            assert h.seat_reads == reads

    def test_a_host_failure_and_an_uncertain_launch_archive_the_minted_id(
        self, tmp_path: Path
    ) -> None:
        down = HostCallFailure("bridge-down", "no answer")
        lost = LaunchOutcome(kind="refused", code="lost", lost_agent_id="lost-agent")
        timeout = LaunchOutcome(kind="no-answer", code="timeout")
        for sub, attr, val, err, extra in (
            ("failure", "turn_failure", down, "host_failure:bridge-down", set()),
            ("raising", "launch_failure", down, "host_failure:bridge-down", set()),
            ("uncertain", "launch_outcome", timeout, "launch_timeout", set()),
            ("lost", "launch_outcome", lost, "launch_lost", {"lost-agent"}),
        ):
            h = FakeHost([_ended('{"a": 1}')])
            setattr(h, attr, val)
            res = _seat_backend(tmp_path / sub, h).complete_json(_request())
            assert (res.ok, res.error) == (False, err)
            assert set(h.archived) == {h.launches[0].agent_id, *extra}

        int_host = FakeHost([_ended('{"a": 1}')])
        int_host.turn_failure = KeyboardInterrupt()
        with pytest.raises(KeyboardInterrupt):
            _seat_backend(tmp_path / "interrupted", int_host).complete_json(_request())
        assert int_host.archived == [int_host.launches[0].agent_id]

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
        backend = _seat_backend(tmp_path, host, profile=_host_profile(max_message_chars=4))
        backend.complete_json(_request())
        folder = Path(host.launches[0].placement.folder)
        files = list(folder.iterdir())
        assert "Read ONLY that one file" in host.sent[0].text and len(files) == 1
        assert files[0].name.startswith("prompt-") and files[0].name.endswith("-call-1.txt")
        assert stat.S_IMODE(os.lstat(files[0]).st_mode) == 0o600
        assert files[0].read_text(encoding="utf-8") == "Chunk: alpha"
        backend.close()
        assert folder.is_dir() and list(folder.iterdir()) == []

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
        parent, profile = tmp_path / "shared_parent", _host_profile(reuse_session=False)
        ha, hb = FakeHost([_ended('{"a": 1}'), _ended('{"a": 2}')]), FakeHost([_ended('{"b": 1}')])
        ba = _seat_backend(tmp_path, ha, profile=profile, scratch_parent=parent)
        bb = _seat_backend(tmp_path, hb, profile=profile, scratch_parent=parent)
        ba.complete_json(_request("c1", "slice-a"))
        ba.complete_json(_request("c2", "slice-b"))
        bb.complete_json(_request("c1", "slice-a"))
        ba.close()
        bb.close()
        assert {Path(x.placement.folder) for x in (*ha.launches, *hb.launches)} == {
            (parent / SCRATCH_FOLDER_NAME).resolve()
        }

    def test_interleaved_backends_isolate_prompt_files_without_cross_deletion(
        self, tmp_path: Path
    ) -> None:
        parent, profile = tmp_path / "shared", _host_profile(max_message_chars=4)
        ha, hb = FakeHost([_ended('{"a": 1}')]), FakeHost([_ended('{"b": 2}')])
        ba = _seat_backend(tmp_path, ha, profile=profile, scratch_parent=parent)
        bb = _seat_backend(tmp_path, hb, profile=profile, scratch_parent=parent)
        assert ba.complete_json(_request("call-0001", "s1", user_prompt="Payload Alpha")).ok
        assert bb.complete_json(_request("call-0001", "s1", user_prompt="Payload Beta")).ok
        folder = Path(ha.launches[0].placement.folder)
        live = sorted(folder.iterdir())
        assert folder == Path(hb.launches[0].placement.folder) and len(live) == 2
        assert {p.read_text(encoding="utf-8") for p in live} == {"Payload Alpha", "Payload Beta"}
        assert all(stat.S_IMODE(os.lstat(p).st_mode) == 0o600 for p in live)
        ba.close()
        assert [p.read_text(encoding="utf-8") for p in folder.iterdir()] == ["Payload Beta"]
        bb.close()
        assert folder.is_dir() and list(folder.iterdir()) == []
        created = write_prompt_file(folder, "seat-tok", "call-0001", "first")
        with pytest.raises(CurationBackendError, match="exclusively"):
            write_prompt_file(folder, "seat-tok", "call-0001", "second")
        assert created.read_text(encoding="utf-8") == "first"
        created.unlink()

    def test_scratch_root_refuses_symlink_non_dir_wrong_uid_loose_mode_and_forbidden_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sym, real = tmp_path / "sym", tmp_path / "real"
        sym.mkdir()
        real.mkdir(mode=0o700)
        (sym / SCRATCH_FOLDER_NAME).symlink_to(real)
        with pytest.raises(CurationBackendError, match="symlink"):
            ensure_scratch_root(parent=sym)
        fparent = tmp_path / "file_parent"
        fparent.mkdir()
        (fparent / SCRATCH_FOLDER_NAME).write_text("not a dir", encoding="utf-8")
        with pytest.raises(CurationBackendError, match="not a directory"):
            ensure_scratch_root(parent=fparent)
        lparent = tmp_path / "loose"
        ldir = lparent / SCRATCH_FOLDER_NAME
        ldir.mkdir(parents=True)
        os.chmod(ldir, 0o777)
        with pytest.raises(CurationBackendError, match="loose permissions"):
            ensure_scratch_root(parent=lparent)
        assert stat.S_IMODE(os.lstat(ldir).st_mode) == 0o777
        forb = tmp_path / "forb"
        ftarget = forb / SCRATCH_FOLDER_NAME
        with pytest.raises(CurationBackendError, match="outside every code and memory worktree"):
            ensure_scratch_root(parent=forb, forbidden_roots=(ftarget,))
        assert not ftarget.exists()
        uid_parent = tmp_path / "uid"
        ensure_scratch_root(parent=uid_parent)
        real_uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
        with pytest.raises(CurationBackendError, match="owned by uid"):
            ensure_scratch_root(parent=uid_parent)

    def test_scratch_startup_sweep_removes_stale_prompt_files_only(self, tmp_path: Path) -> None:
        folder, now = ensure_scratch_root(parent=tmp_path / "sweep"), 1_700_100_000.0
        stale, fresh = folder / "prompt-oldseat-call-1.txt", folder / "prompt-liveseat-call-2.txt"
        unrelated, link = folder / "notes.txt", folder / "prompt-link-call-3.txt"
        for p in (stale, fresh, unrelated):
            p.write_text("data", encoding="utf-8")
        link.symlink_to(fresh)
        os.utime(stale, (now - STALE_PROMPT_MAX_AGE_SECONDS - 60,) * 2)
        os.utime(fresh, (now - 3600,) * 2)
        os.utime(unrelated, (now - STALE_PROMPT_MAX_AGE_SECONDS * 2,) * 2)
        ensure_scratch_root(parent=tmp_path / "sweep", now=lambda: now)
        assert not stale.exists() and fresh.exists() and unrelated.exists() and link.is_symlink()

    def test_prompt_files_unlinked_on_rotation_failure_exhausted_repair_and_interrupt(
        self, tmp_path: Path
    ) -> None:
        prof, parent = _host_profile(max_message_chars=4, reuse_session=False), tmp_path / "exit"
        folder = (parent / SCRATCH_FOLDER_NAME).resolve()

        def _sb(h: FakeHost) -> HostSeatBackend:
            return _seat_backend(tmp_path, h, profile=prof, scratch_parent=parent)

        rot = _sb(FakeHost([_ended('{"a": 1}'), _ended('{"a": 2}')]))
        assert rot.complete_json(_request("c1", "slice-a")).ok
        first = list(folder.iterdir())
        assert len(first) == 1 and rot.complete_json(_request("c2", "slice-b")).ok
        second = list(folder.iterdir())
        assert len(second) == 1 and second[0] != first[0] and not first[0].exists()
        rot.close()
        assert list(folder.iterdir()) == []
        fail = _sb(FakeHost([hp.TurnRead(state="ended", outcome="failed")]))
        assert not fail.complete_json(_request("c3")).ok and list(folder.iterdir()) == []
        bad = _sb(FakeHost([_ended("not json")]))
        assert not bad.complete_json(_request("c4", max_json_retries=0)).ok
        assert list(folder.iterdir()) == []
        int_host = FakeHost([_ended('{"a": 1}')])
        int_host.turn_failure = KeyboardInterrupt()
        with pytest.raises(KeyboardInterrupt):
            _sb(int_host).complete_json(_request("c5"))
        assert list(folder.iterdir()) == [] and folder.is_dir()


class TestFactory:
    def test_factory_builds_the_named_backend_and_refuses_an_unknown_profile(
        self, tmp_path: Path
    ) -> None:
        cloud = CuratorProfileSettings(kind="host_seat", harness="claude", max_context=200_000)
        settings = AgenticSettings(
            curator_pipeline=KernelCuratorPipelineSettings(
                default_profile="local",
                profiles={"local": _probe_prof("json_schema"), "cloud": cloud},
            )
        )
        config = _config(tmp_path)
        assert isinstance(factory.build_backend(settings, config), OpenAICompatBackend)
        assert isinstance(factory.build_backend(settings, config, "cloud"), HostSeatBackend)
        with pytest.raises(CurationBackendError, match="known: cloud, local"):
            factory.build_backend(settings, config, "missing")
        with pytest.raises(CurationBackendError, match="defaultProfile"):
            factory.build_backend(AgenticSettings(), config)
