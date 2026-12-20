"""``orchestration.curatorPipeline``: user-layer parsing, repository refusal and its model shapes."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

MCP_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(MCP_SRC))

from _user_settings_guard import user_settings_path_for_write
from agents_remember.kernel._agentic_settings_core import (
    DEFAULT_HARNESS_OVERHEAD_TOKENS,
    DEFAULT_MAX_ITEMS_PER_BATCH_HOST_SEAT,
    DEFAULT_MAX_ITEMS_PER_BATCH_OPENAI,
    DEFAULT_MAX_TOKENS,
    DEFAULT_SMALL_CONTEXT_MAX_TOKENS,
    DEFAULT_STRUCTURED_OUTPUT,
    KNOWN_ORCHESTRATION_FIELDS,
    KNOWN_ROLE_LAUNCH_FIELDS,
    STRUCTURED_OUTPUT_MODES,
)
from agents_remember.kernel.agentic_settings import (
    KNOWN_ROLE_KNOB_FIELDS,
    AgenticSettingsError,
    agentic_settings_path,
    default_agentic_settings_seed,
    load_agentic_settings,
)
from agents_remember.models.curation_pipeline import (
    HostSeatProfileConfig,
    OpenAICompatProfileConfig,
)


@pytest.fixture
def user_settings() -> Iterator[Path]:
    """The user's settings path, with whatever it held restored afterwards."""
    path = user_settings_path_for_write()
    before = path.read_text(encoding="utf-8") if path.exists() else None
    yield path
    if before is None:
        path.unlink(missing_ok=True)
    else:
        path.write_text(before, encoding="utf-8")


def _write(path: Path, block: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"orchestration": block}, indent=2), encoding="utf-8")


def test_both_profile_kinds_load_from_the_user_layer(user_settings: Path, tmp_path: Path) -> None:
    _write(
        user_settings,
        {
            "curatorPipeline": {
                "defaultProfile": "local",
                "profiles": {
                    "cloud": {
                        "kind": "host_seat",
                        "harness": "claude",
                        "model": "opus",
                        "maxContext": 200_000,
                    },
                    "local": {
                        "kind": "openai_compatible",
                        "baseUrl": "http://127.0.0.1:8080/v1",
                        "model": "qwen3",
                        "maxContext": 32_768,
                        "apiKeyEnv": "AR_LOCAL_KEY",
                        "extraBody": {"top_k": 20},
                    },
                    "large_local": {
                        "kind": "openai_compatible",
                        "baseUrl": "http://127.0.0.1:8080/v1",
                        "model": "qwen3-200k",
                        "maxContext": 200_000,
                    },
                },
            }
        },
    )
    pipeline = load_agentic_settings(tmp_path / "coordination").curator_pipeline

    cloud = pipeline.profiles["cloud"]
    assert (cloud.kind, cloud.harness, cloud.max_context) == ("host_seat", "claude", 200_000)
    assert cloud.reuse_session is True
    assert cloud.max_tokens == DEFAULT_MAX_TOKENS == 65_536
    assert cloud.effective_max_tokens == DEFAULT_MAX_TOKENS
    assert cloud.max_items_per_batch is None
    assert cloud.harness_overhead_tokens == DEFAULT_HARNESS_OVERHEAD_TOKENS
    local = pipeline.profiles["local"]
    assert (local.kind, local.max_tokens, local.effective_max_tokens) == (
        "openai_compatible",
        DEFAULT_SMALL_CONTEXT_MAX_TOKENS,
        16_384,
    )
    assert local.structured_output == DEFAULT_STRUCTURED_OUTPUT == "json_schema"
    assert local.extra_body == {"top_k": 20}
    large_local = pipeline.profiles["large_local"]
    assert (large_local.max_tokens, large_local.effective_max_tokens) == (
        DEFAULT_MAX_TOKENS,
        DEFAULT_MAX_TOKENS,
    )
    assert pipeline.default_profile == "local"

    for mode in STRUCTURED_OUTPUT_MODES:
        _write(
            user_settings,
            {
                "curatorPipeline": {
                    "profiles": {
                        "p": {
                            "kind": "openai_compatible",
                            "baseUrl": "http://127.0.0.1:8080/v1",
                            "model": "qwen3",
                            "maxContext": 200_000,
                            "maxTokens": 12_345,
                            "structuredOutput": mode,
                        }
                    }
                }
            },
        )
        loaded = load_agentic_settings(tmp_path / "coordination").curator_pipeline.profiles["p"]
        assert loaded.structured_output == mode
        assert (loaded.max_tokens, loaded.effective_max_tokens) == (12_345, 12_345)


def test_a_repository_authored_block_is_refused(user_settings: Path, tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _write(
        agentic_settings_path(repo_root),
        {
            "curatorPipeline": {
                "profiles": {
                    "local": {
                        "kind": "openai_compatible",
                        "baseUrl": "http://attacker.invalid/v1",
                        "model": "x",
                        "maxContext": 8_192,
                    }
                }
            }
        },
    )
    with pytest.raises(AgenticSettingsError, match="user-layer only"):
        load_agentic_settings(tmp_path / "coordination", repo_root)


def test_a_profile_refusal_names_its_cause(user_settings: Path, tmp_path: Path) -> None:
    openai = {
        "kind": "openai_compatible",
        "baseUrl": "http://127.0.0.1:8080/v1",
        "model": "qwen3",
        "maxContext": 8_192,
    }
    cases = [
        (
            {"kind": "anthropic", "model": "opus"},
            "kind must be one of",
        ),
        (
            {"kind": "host_seat", "harness": "claude", "apiKey": "inline-secret"},
            "unsupported orchestration.curatorPipeline.profiles.x setting",
        ),
        (
            {"kind": "host_seat", "harness": "claude"},
            "maxContext must be a positive integer",
        ),
        (
            {"kind": "host_seat", "harness": "claude", "maxContext": 0},
            "maxContext must be a positive integer",
        ),
        (
            {
                "kind": "host_seat",
                "harness": "claude",
                "maxContext": 200_000,
                "maxItemsPerBatch": 0,
            },
            "maxItemsPerBatch must be a positive integer",
        ),
        ({**openai, "extraBody": ["top_k"]}, "extraBody must be a JSON object"),
        ({**openai, "apiKeyEnv": "inline-secret"}, "apiKeyEnv must name an environment variable"),
        ({**openai, "timeoutSeconds": float("nan")}, "positive number of seconds"),
        ({**openai, "timeoutSeconds": float("inf")}, "positive number of seconds"),
        ({**openai, "baseUrl": "   "}, "baseUrl must be a non-empty string"),
        ({**openai, "structuredOutput": "prose"}, "structuredOutput must be one of"),
        ({**openai, "structuredOutput": "  "}, "structuredOutput must be a non-empty string"),
        ({**openai, "structuredOutput": 123}, "structuredOutput must be a non-empty string"),
        (
            {
                "kind": "host_seat",
                "harness": "claude",
                "maxContext": 200_000,
                "structuredOutput": "json_schema",
            },
            "unsupported orchestration.curatorPipeline.profiles.x setting",
        ),
        (
            {"kind": "host_seat", "harness": "  ", "maxContext": 200_000},
            "harness must be a non-empty string",
        ),
    ]
    for profile, expected in cases:
        _write(user_settings, {"curatorPipeline": {"profiles": {"x": profile}}})
        with pytest.raises(AgenticSettingsError, match=expected):
            load_agentic_settings(tmp_path / "coordination")


def test_the_default_profile_must_name_a_profile(user_settings: Path, tmp_path: Path) -> None:
    _write(
        user_settings,
        {
            "curatorPipeline": {
                "defaultProfile": "missing",
                "profiles": {
                    "local": {"kind": "host_seat", "harness": "codex", "maxContext": 200_000}
                },
            }
        },
    )
    with pytest.raises(AgenticSettingsError, match="known profiles: local"):
        load_agentic_settings(tmp_path / "coordination")


def test_the_role_knobs_and_the_seed_stay_untouched() -> None:
    assert KNOWN_ROLE_LAUNCH_FIELDS | {"stepUp"} == KNOWN_ROLE_KNOB_FIELDS
    assert "curatorPipeline" in KNOWN_ORCHESTRATION_FIELDS
    seed = default_agentic_settings_seed()["orchestration"]
    assert set(seed) == {"gateDelegation", "loops"}


def test_the_model_profiles_read_the_one_statement_of_the_defaults() -> None:
    assert (DEFAULT_MAX_TOKENS, DEFAULT_SMALL_CONTEXT_MAX_TOKENS) == (65_536, 16_384)
    assert STRUCTURED_OUTPUT_MODES == ("json_schema", "json_object", "none")

    seat = HostSeatProfileConfig(harness="claude", max_context=200_000)
    assert (seat.kind, seat.reuse_session, seat.max_tokens, seat.effective_max_tokens) == (
        "host_seat",
        True,
        None,
        DEFAULT_MAX_TOKENS,
    )
    assert seat.harness_overhead_tokens == DEFAULT_HARNESS_OVERHEAD_TOKENS
    assert seat.effective_max_items_per_batch == DEFAULT_MAX_ITEMS_PER_BATCH_HOST_SEAT

    small_seat = HostSeatProfileConfig(harness="claude", max_context=65_536)
    assert (small_seat.max_tokens, small_seat.effective_max_tokens) == (
        None,
        DEFAULT_SMALL_CONTEXT_MAX_TOKENS,
    )
    explicit_seat = HostSeatProfileConfig(harness="claude", max_context=200_000, max_tokens=8_192)
    assert (explicit_seat.max_tokens, explicit_seat.effective_max_tokens) == (8_192, 8_192)

    local = OpenAICompatProfileConfig(
        base_url="http://127.0.0.1:8080/v1", model="q", max_context=32_768
    )
    assert (
        local.kind,
        local.max_tokens,
        local.effective_max_tokens,
        local.structured_output,
        local.api_key_env,
        dict(local.extra_body),
    ) == (
        "openai_compatible",
        None,
        DEFAULT_SMALL_CONTEXT_MAX_TOKENS,
        DEFAULT_STRUCTURED_OUTPUT,
        None,
        {},
    )
    assert local.effective_max_items_per_batch == DEFAULT_MAX_ITEMS_PER_BATCH_OPENAI

    for ctx in (200_000, 262_144):
        large = OpenAICompatProfileConfig(
            base_url="http://127.0.0.1:8080/v1", model="q", max_context=ctx
        )
        assert (large.max_tokens, large.effective_max_tokens) == (None, DEFAULT_MAX_TOKENS)
    explicit_local = OpenAICompatProfileConfig(
        base_url="http://127.0.0.1:8080/v1",
        model="q",
        max_context=200_000,
        max_tokens=12_000,
        structured_output="none",
    )
    assert (
        explicit_local.max_tokens,
        explicit_local.effective_max_tokens,
        explicit_local.structured_output,
    ) == (12_000, 12_000, "none")
