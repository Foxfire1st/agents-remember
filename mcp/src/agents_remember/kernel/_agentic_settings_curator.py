"""``orchestration.curatorPipeline``: the user's named backends for the curated pipeline.

The block is user-layer only. It names profiles and their bounds, and it is parsed into
kernel-local shapes so the settings family keeps its rank: no kernel module imports the
``models.curation_pipeline`` vocabulary, and the factory adapts these values at its own rank.

Every profile fails loud on an unknown key, an unknown kind, a wrong-typed bound, a key name
that is not an environment-variable name, or an ``extraBody`` that is not a JSON object.
"""

from __future__ import annotations

import math
import re
from typing import Any

from agents_remember.kernel._agentic_settings_core import (
    DEFAULT_HARNESS_OVERHEAD_TOKENS,
    DEFAULT_STRUCTURED_OUTPUT,
    DEFAULT_TIMEOUT_SECONDS,
    KNOWN_CURATOR_PIPELINE_FIELDS,
    KNOWN_CURATOR_PROFILE_FIELDS,
    STRUCTURED_OUTPUT_MODES,
    AgenticSettingsError,
    CuratorProfileSettings,
    KernelCuratorPipelineSettings,
    _refuse_unknown,
    _require_object,
    _require_positive_int,
    _require_string,
    default_max_tokens_for_context,
)

CURATOR_BACKEND_KINDS = ("host_seat", "openai_compatible")
# An environment-variable name: a shell identifier, never a value. A key written inline is
# refused here so a secret cannot be stored in a settings file by mistake.
_ENV_VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _parse_curator_pipeline(raw: object, *, source: str) -> KernelCuratorPipelineSettings:
    """Parse the whole block: the default name and every named profile."""
    if raw is None:
        return KernelCuratorPipelineSettings()
    block = _require_object(raw, "orchestration.curatorPipeline", source)
    _refuse_unknown(block, KNOWN_CURATOR_PIPELINE_FIELDS, "orchestration.curatorPipeline", source)
    profiles_raw = _require_object(
        block.get("profiles", {}), "orchestration.curatorPipeline.profiles", source
    )
    profiles = {
        name: _parse_profile(name, value, source=source) for name, value in profiles_raw.items()
    }
    return KernelCuratorPipelineSettings(
        default_profile=_parse_default_profile(block.get("defaultProfile"), profiles, source),
        profiles=profiles,
    )


def _parse_default_profile(
    raw: object, profiles: dict[str, CuratorProfileSettings], source: str
) -> str | None:
    if raw is None:
        return None
    owner = "orchestration.curatorPipeline.defaultProfile"
    default = _require_string(raw, owner, source)
    if default not in profiles:
        known = ", ".join(sorted(profiles)) or "(none)"
        raise AgenticSettingsError(
            f"{owner} names {default!r}, which orchestration.curatorPipeline.profiles does not "
            f"hold; known profiles: {known}: {source}"
        )
    return default


def _parse_profile(name: object, raw: object, *, source: str) -> CuratorProfileSettings:
    if not isinstance(name, str) or not name.strip():
        raise AgenticSettingsError(
            f"orchestration.curatorPipeline.profiles names {name!r}; a profile name must be a "
            f"non-empty string: {source}"
        )
    owner = f"orchestration.curatorPipeline.profiles.{name}"
    entry = _require_object(raw, owner, source)
    kind = _require_string(entry.get("kind"), f"{owner}.kind", source)
    if kind == "host_seat":
        return _parse_host_seat(entry, owner, source)
    if kind == "openai_compatible":
        return _parse_openai_compatible(entry, owner, source)
    allowed = ", ".join(CURATOR_BACKEND_KINDS)
    raise AgenticSettingsError(f"{owner}.kind must be one of: {allowed}; got {kind!r}: {source}")


def _parse_host_seat(entry: dict[str, Any], owner: str, source: str) -> CuratorProfileSettings:
    _refuse_unknown(entry, KNOWN_CURATOR_PROFILE_FIELDS["host_seat"], owner, source)
    max_context = _require_positive_int(entry.get("maxContext"), f"{owner}.maxContext", source)
    overhead = _positive_int_or(
        entry, "harnessOverheadTokens", owner, source, default=DEFAULT_HARNESS_OVERHEAD_TOKENS
    )
    default_max = default_max_tokens_for_context(max_context, overhead_tokens=overhead)
    return CuratorProfileSettings(
        kind="host_seat",
        harness=_require_string(entry.get("harness"), f"{owner}.harness", source),
        model=_optional_string(entry, "model", owner, source),
        effort=_optional_string(entry, "effort", owner, source),
        max_context=max_context,
        max_tokens=_positive_int_or(entry, "maxTokens", owner, source, default=default_max),
        max_items_per_batch=_optional_positive_int(entry, "maxItemsPerBatch", owner, source),
        reuse_session=_optional_bool(entry, "reuseSession", owner, source, default=True),
        harness_overhead_tokens=overhead,
        max_message_chars=_optional_positive_int(entry, "maxMessageChars", owner, source),
        timeout_seconds=_optional_positive_number(
            entry, "timeoutSeconds", owner, source, default=DEFAULT_TIMEOUT_SECONDS
        ),
    )


def _parse_openai_compatible(
    entry: dict[str, Any], owner: str, source: str
) -> CuratorProfileSettings:
    _refuse_unknown(entry, KNOWN_CURATOR_PROFILE_FIELDS["openai_compatible"], owner, source)
    extra_body = entry.get("extraBody", {})
    if not isinstance(extra_body, dict):
        raise AgenticSettingsError(
            f"{owner}.extraBody must be a JSON object of request fields: {source}"
        )
    max_context = _require_positive_int(entry.get("maxContext"), f"{owner}.maxContext", source)
    default_max = default_max_tokens_for_context(max_context, overhead_tokens=0)
    return CuratorProfileSettings(
        kind="openai_compatible",
        base_url=_require_string(entry.get("baseUrl"), f"{owner}.baseUrl", source),
        model=_require_string(entry.get("model"), f"{owner}.model", source),
        max_context=max_context,
        max_tokens=_positive_int_or(entry, "maxTokens", owner, source, default=default_max),
        max_items_per_batch=_optional_positive_int(entry, "maxItemsPerBatch", owner, source),
        api_key_env=_optional_api_key_env(entry, owner, source),
        extra_body=dict(extra_body),
        structured_output=_optional_structured_output(entry, owner, source),
        timeout_seconds=_optional_positive_number(
            entry, "timeoutSeconds", owner, source, default=DEFAULT_TIMEOUT_SECONDS
        ),
    )


def _optional_string(entry: dict[str, Any], key: str, owner: str, source: str) -> str | None:
    if key not in entry:
        return None
    return _require_string(entry[key], f"{owner}.{key}", source)


def _optional_positive_int(
    entry: dict[str, Any], key: str, owner: str, source: str, *, default: int | None = None
) -> int | None:
    if key not in entry:
        return default
    return _require_positive_int(entry[key], f"{owner}.{key}", source)


def _positive_int_or(
    entry: dict[str, Any], key: str, owner: str, source: str, *, default: int
) -> int:
    value = _optional_positive_int(entry, key, owner, source)
    return default if value is None else value


def _optional_bool(
    entry: dict[str, Any], key: str, owner: str, source: str, *, default: bool
) -> bool:
    if key not in entry:
        return default
    value = entry[key]
    if not isinstance(value, bool):
        raise AgenticSettingsError(f"{owner}.{key} must be true or false: {source}")
    return value


def _optional_positive_number(
    entry: dict[str, Any], key: str, owner: str, source: str, *, default: float
) -> float:
    if key not in entry:
        return default
    value = entry[key]
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise AgenticSettingsError(f"{owner}.{key} must be a positive number of seconds: {source}")
    return float(value)


def _optional_api_key_env(entry: dict[str, Any], owner: str, source: str) -> str | None:
    value = _optional_string(entry, "apiKeyEnv", owner, source)
    if value is None:
        return None
    if not _ENV_VAR_NAME.fullmatch(value):
        raise AgenticSettingsError(
            f"{owner}.apiKeyEnv must name an environment variable, never hold a key: {source}"
        )
    return value


def _optional_structured_output(entry: dict[str, Any], owner: str, source: str) -> str:
    if "structuredOutput" not in entry:
        return DEFAULT_STRUCTURED_OUTPUT
    value = _require_string(entry["structuredOutput"], f"{owner}.structuredOutput", source)
    if value not in STRUCTURED_OUTPUT_MODES:
        allowed = ", ".join(STRUCTURED_OUTPUT_MODES)
        raise AgenticSettingsError(
            f"{owner}.structuredOutput must be one of: {allowed}; got {value!r}: {source}"
        )
    return value
