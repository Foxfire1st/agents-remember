"""Resolve one named ``orchestration.curatorPipeline`` profile into a live backend.

The settings kernel parses the user's block into its own shapes so it never imports this
package's model vocabulary; this factory is the one place the two meet. A missing profile, an
absent default and a profile without its required fields are configuration refusals here, before
any seat is launched or any request is sent.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Literal, cast

from agents_remember.application.curation_pipeline.backends.host_seat import (
    HostSeatBackend,
    HostSeatOptions,
)
from agents_remember.application.curation_pipeline.backends.openai_compat import OpenAICompatBackend
from agents_remember.application.curation_pipeline.backends.preflight import (
    SUPPORTED_HOST_SEAT_HARNESS,
    resolve_profile_name,
    unsupported_host_seat_reason,
    verify_host_seat_preflight,
)
from agents_remember.application.curation_pipeline.backends.protocol import CurationModelBackend
from agents_remember.errors import CurationBackendError
from agents_remember.kernel._agentic_settings_core import STRUCTURED_OUTPUT_MODES
from agents_remember.kernel.agentic_settings import AgenticSettings, CuratorProfileSettings
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.curation_pipeline import (
    HostSeatProfileConfig,
    OpenAICompatProfileConfig,
)


def build_backend(
    settings: AgenticSettings,
    config: McpRuntimeConfig,
    name: str | None = None,
    *,
    on_seat_change: Callable[[str, str], None] | None = None,
    verify_exclusion: bool = False,
) -> CurationModelBackend:
    """Build the named profile's backend, or the default profile's when no name is given."""
    pipeline = settings.curator_pipeline
    profile_name = resolve_profile_name(pipeline, name, infer_sole=False)
    profile = pipeline.profiles[profile_name]
    return _backend_for(
        profile_name,
        profile,
        config,
        on_seat_change=on_seat_change,
        verify_exclusion=verify_exclusion,
    )


def _backend_for(
    name: str,
    profile: CuratorProfileSettings,
    config: McpRuntimeConfig,
    *,
    on_seat_change: Callable[[str, str], None] | None = None,
    verify_exclusion: bool = False,
) -> CurationModelBackend:
    if profile.kind == "host_seat":
        host_profile = _host_seat_profile(name, profile)
        if host_profile.harness != SUPPORTED_HOST_SEAT_HARNESS:
            raise CurationBackendError(unsupported_host_seat_reason(name, host_profile.harness))
        if verify_exclusion:
            verify_host_seat_preflight(name, profile, config)
        return HostSeatBackend(
            config,
            host_profile,
            HostSeatOptions(
                forbidden_roots=_forbidden_roots(config),
                on_seat_change=on_seat_change,
            ),
        )
    if profile.kind == "openai_compatible":
        return OpenAICompatBackend(_openai_profile(name, profile))
    raise CurationBackendError(
        f"orchestration.curatorPipeline.profiles.{name}.kind is {profile.kind!r}; the supported "
        f"kinds are host_seat and openai_compatible"
    )


def _forbidden_roots(config: McpRuntimeConfig) -> tuple[Path, ...]:
    """Every root a curated seat's scratch folder must stay out of, resolved and deduplicated.

    The workspace and the coordination root hold the user's and the product's files, the
    transcript root holds tool logs, and every configured repository holds a code root and its
    memory root. A scratch folder inside any of them would put an empty-looking folder in a tree
    a harness may list, so the factory states them all and the seat refuses the parent.
    """
    roots = [config.workspace_root, config.coordination_root, config.transcript_root]
    for repository in config.repositories.values():
        roots.append(repository.path)
        if repository.memory_root is not None:
            roots.append(repository.memory_root)
    return tuple(dict.fromkeys(root.resolve() for root in roots))


def _host_seat_profile(name: str, profile: CuratorProfileSettings) -> HostSeatProfileConfig:
    missing = [
        key
        for key, value in (("harness", profile.harness), ("maxContext", profile.max_context))
        if value is None
    ]
    if missing:
        raise CurationBackendError(
            f"orchestration.curatorPipeline.profiles.{name} is a host_seat profile without "
            f"{', '.join(missing)}; state them in the user's settings"
        )
    assert profile.harness is not None and profile.max_context is not None
    return HostSeatProfileConfig(
        harness=profile.harness,
        max_context=profile.max_context,
        model=profile.model,
        effort=profile.effort,
        reuse_session=profile.reuse_session,
        max_tokens=profile.effective_max_tokens,
        harness_overhead_tokens=profile.harness_overhead_tokens,
        max_items_per_batch=profile.max_items_per_batch,
        max_message_chars=profile.max_message_chars,
        timeout_seconds=profile.timeout_seconds,
    )


def _openai_profile(name: str, profile: CuratorProfileSettings) -> OpenAICompatProfileConfig:
    missing = [
        key
        for key, value in (
            ("baseUrl", profile.base_url),
            ("model", profile.model),
            ("maxContext", profile.max_context),
        )
        if value is None
    ]
    if missing:
        raise CurationBackendError(
            f"orchestration.curatorPipeline.profiles.{name} is an openai_compatible profile "
            f"without {', '.join(missing)}; state them in the user's settings"
        )
    assert profile.base_url is not None and profile.model is not None
    assert profile.max_context is not None
    if profile.structured_output not in STRUCTURED_OUTPUT_MODES:
        allowed = ", ".join(STRUCTURED_OUTPUT_MODES)
        raise CurationBackendError(
            f"orchestration.curatorPipeline.profiles.{name}.structuredOutput must be one of: "
            f"{allowed}; got {profile.structured_output!r}"
        )
    mode = cast(Literal["json_schema", "json_object", "none"], profile.structured_output)
    return OpenAICompatProfileConfig(
        base_url=profile.base_url,
        model=profile.model,
        max_context=profile.max_context,
        max_tokens=profile.effective_max_tokens,
        max_items_per_batch=profile.max_items_per_batch,
        api_key_env=profile.api_key_env,
        extra_body=dict(profile.extra_body),
        structured_output=mode,
        timeout_seconds=profile.timeout_seconds,
    )
