"""Typed agentic settings models, constants, and validation primitives.

The settings family (``orchestration.*``) is merged from a global and an optional
repo-local settings file. This module owns the typed models, the fail-loud key
vocabularies, the shared shape/type validators, and the seeded defaults; the
parsers live in responsibility-split siblings and the loader in
:mod:`agents_remember.kernel.agentic_settings`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents_remember.errors import AgentsRememberError
from agents_remember.kernel.harnesses import HARNESS_IDS
from agents_remember.kernel.primitives.gate_policy import (
    DEFAULT_GATE_POLICY,
    GatePolicy,
)
from agents_remember.kernel.primitives.user_settings_location import (
    UserSettingsLocationError,
    require_user_settings_path,
    settings_upgrade_command,
    user_settings_path,
)
from agents_remember.kernel.recorded_reads import observed_path_exists
from agents_remember.models.role_identity import canonical_role


class AgenticSettingsError(AgentsRememberError):
    """Raised when an agentic settings file is malformed or carries unknown ``orchestration.*`` keys."""


# The one statement of the curated pipeline's defaults. The parser, these kernel dataclasses and
# the served profile shapes all read these constants, so a change lands in one place; the served
# models import them from here because the settings family must never import models back.
DEFAULT_HARNESS_OVERHEAD_TOKENS = 32_768
DEFAULT_MAX_TOKENS = 65_536
DEFAULT_SMALL_CONTEXT_MAX_TOKENS = 16_384
_MIN_CONTEXT_ROOM_FOR_DEFAULT_MAX_TOKENS = 12_288
_MIN_HOST_SEAT_ROOM_FOR_DEFAULT_MAX_TOKENS = 32_768
STRUCTURED_OUTPUT_MODES = ("json_schema", "json_object", "none")
DEFAULT_STRUCTURED_OUTPUT = "json_schema"
DEFAULT_TIMEOUT_SECONDS = 300.0
DEFAULT_MAX_ITEMS_PER_BATCH_OPENAI = 4
DEFAULT_MAX_ITEMS_PER_BATCH_HOST_SEAT = 16
# Synthetic user-layer-only Curator harness selector; never added to global HARNESS_IDS.
CURATOR_PIPELINE_HARNESS = "curator-pipeline"


def default_max_tokens_for_context(max_context: int, *, overhead_tokens: int = 0) -> int:
    """Select the 64k default output cap when ``max_context`` permits, else 16k."""
    required_room = (
        _MIN_HOST_SEAT_ROOM_FOR_DEFAULT_MAX_TOKENS
        if overhead_tokens > 0
        else _MIN_CONTEXT_ROOM_FOR_DEFAULT_MAX_TOKENS
    )
    if max_context - DEFAULT_MAX_TOKENS - overhead_tokens >= required_room:
        return DEFAULT_MAX_TOKENS
    return DEFAULT_SMALL_CONTEXT_MAX_TOKENS


# The fail-loud key families. Every set names the complete schema of its level;
# anything else raises AgenticSettingsError with the offending file's path.
KNOWN_ORCHESTRATION_FIELDS = frozenset(
    {
        "gateDelegation",
        "loops",
        "roles",
        "rolesPerLevel",
        "concurrency",
        "spawn",
        "harnesses",
        "qualityGate",
        # MIK-R117: the bound on the characters of one role_message text.
        "roleMessageLimit",
        # MIK-R152: the bound on the seconds one landing commit-check run may take.
        "landing",
        # The user's named backends for the curated pipeline; user-layer only.
        "curatorPipeline",
    }
)
# ``orchestration.curatorPipeline`` states a default name and the profiles it names. A profile
# is one backend kind with that kind's own closed field set; an unknown key or kind fails loud.
KNOWN_CURATOR_PIPELINE_FIELDS = frozenset({"defaultProfile", "profiles"})
KNOWN_CURATOR_PROFILE_FIELDS = {
    "host_seat": frozenset(
        {
            "kind",
            "harness",
            "model",
            "effort",
            "maxContext",
            "maxTokens",
            "maxItemsPerBatch",
            "reuseSession",
            "harnessOverheadTokens",
            "maxMessageChars",
            "timeoutSeconds",
        }
    ),
    "openai_compatible": frozenset(
        {
            "kind",
            "baseUrl",
            "model",
            "maxContext",
            "maxTokens",
            "maxItemsPerBatch",
            "apiKeyEnv",
            "extraBody",
            "structuredOutput",
            "timeoutSeconds",
        }
    ),
}
# MIK-R152 rule 6: the bound on the seconds one landing commit-check run may take,
# read from ``orchestration.landing``; where the settings name none, the run is
# stopped with its children after this many seconds.
DEFAULT_COMMIT_CHECK_TIMEOUT_SECONDS = 900
KNOWN_LANDING_FIELDS = frozenset({"commitCheckTimeoutSeconds"})
# MIK-R113 rule 4: keys an earlier build read and this one does not. A file that holds one
# loads; none is read or checked, and :func:`unused_orchestration_keys` names the ones it holds.
UNUSED_ORCHESTRATION_FIELDS = frozenset({"expectations", "supervisor", "agentNotifier"})
UNUSED_HARNESS_ENTRY_FIELDS = frozenset(
    {
        "name",
        "command",
        "argv",
        "modelFlag",
        "effortFlag",
        "effortFlagValues",
        "effortSessionValues",
        "effortSessionCommand",
    }
)
UNUSED_ROLE_KNOB_FIELDS = frozenset({"launchArgs", "promptKeywords", "sessionCommands"})
KNOWN_GATE_DELEGATION_FIELDS = frozenset({"policy", "kinds", "requireReviewerVerdictAtSeams"})
KNOWN_GATE_POLICY_KIND_FIELDS = frozenset({"role", "requireReviewerVerdict"})
# Optional hard cap for the full Dagger quality gate. When absent, the container runtime's
# host RAM and swap own pressure response; this scalar remains for constrained lifecycle runs.
KNOWN_QUALITY_GATE_FIELDS = frozenset({"memoryCapBytes", "masterFullCheck"})
KNOWN_LOOPS_FIELDS = frozenset({"defaults", "perLevel", "perMaster"})
KNOWN_LOOP_DEFAULTS_FIELDS = frozenset({"maxRounds", "reviewerReuse", "complexity"})
KNOWN_LOOP_COMPLEXITY_FIELDS = frozenset({"fullLoopAt", "builderAt"})
KNOWN_LOOP_LEVELS = frozenset({"leaf", "master", "portfolio"})
KNOWN_LOOP_LEVEL_FIELDS = frozenset({"loop"})
# The dispatch-time complexity scale (blast radius x novelty x size) the loop
# thresholds are expressed on (l-01 The Three-Party Loop).
COMPLEXITY_SCALE = ("low", "medium", "high")
# The nine portable role lifecycles the l-01 registry defines. Kept in step with
# ``models.role_capsules.vocabulary.CAPSULE_ROLES`` by a test: an orchestration knob
# addressed to a role the registry does not publish must fail loud, and a role the
# registry publishes must be configurable.
KNOWN_ROLES = frozenset(
    {
        "architect",
        "orchestrator",
        "manager",
        "worker",
        "curator",
        "reviewer",
        "consolidator",
        "investigator",
        "bootstrap",
    }
)
# The leaf roles whose failed review rounds a step-up counts: each authors the change a review
# round judges (the Worker the code, the Curator and the Consolidator the memory), so repeated
# failed rounds speak about that seat's model. A Reviewer judges and is never counted.
STEP_UP_COUNTED_ROLES = frozenset({"worker", "curator", "consolidator"})
# Removed role names remain readable as reported, inert settings keys.
UNUSED_ROLES = frozenset({"designer", "strategist"})

# The host capabilities that carry a launch block but are not lifecycle seats (L104-B17). The
# role family is the one landed owner of launch choices and of their per-field provenance, so a
# capability's choices are admitted under ``orchestration.roles.<capability id>`` -- the key the
# product's design names -- and are refused by the same rules a seat's row is (repo-local rows
# carry no permission authority). A capability is never dispatchable as a seat: ``CAPSULE_ROLES``,
# the dispatch tables and ``ROLE_LEVELS`` stay seat-only, and nothing resolves one from here.
CAPABILITY_IDS = frozenset({"review-presenter"})
# The rows that refine one seat's row for one kind of task. Each is admitted under
# ``orchestration.roles`` and ``orchestration.rolesPerLevel.<level>`` with every key a seat's row
# takes, extra arguments included, because the seat it refines is an ordinary role seat and not a
# confined capability. It is never a role: no start selects it, and the seat's launch reads it
# field by field over the seat's own row (``cli/seat_variant_rows.py``).
CONSOLIDATION_REVIEWER_ROW = "consolidation-reviewer"
SEAT_VARIANT_ROWS = frozenset({CONSOLIDATION_REVIEWER_ROW})
KNOWN_ROLE_LAUNCH_FIELDS = frozenset(
    {
        "harness",
        "model",
        "effort",
        "serviceTier",
        "mode",
        "featureValues",
        "notes",
        "extraArgs",
    }
)
# MIK-R192: the harnesses whose host provider takes extra command-line arguments in this build
# (the pinned host spreads ``providerOptions.extraArgs`` into that provider's spawn). It is a
# release fact like the host version and the Node pin, shipped in the host's release contract file;
# the host's runtime settings read it from here, and a harness entry, a role row or a per-level row
# that names any other harness is refused when the settings load.
_HOST_RELEASE_CONTRACT = (
    Path(__file__).resolve().parents[1] / "package_data" / "paseo_host" / "contract.json"
)


def extra_args_providers(contract: object) -> tuple[str, ...]:
    """The release contract's ``extraArgsProviders``: a list of harness ids, else a loud refusal."""

    providers = contract.get("extraArgsProviders") if isinstance(contract, dict) else None
    if not isinstance(providers, list) or not all(
        isinstance(provider, str) and provider for provider in providers
    ):
        raise ValueError(
            f"{_HOST_RELEASE_CONTRACT} must name extraArgsProviders as a list of harness ids; "
            f"it holds {providers!r}"
        )
    return tuple(providers)


EXTRA_ARGS_PROVIDER_IDS: tuple[str, ...] = extra_args_providers(
    json.loads(_HOST_RELEASE_CONTRACT.read_text(encoding="utf-8"))
)
EXTRA_ARGS_HARNESSES = frozenset(EXTRA_ARGS_PROVIDER_IDS)
# MIK-R192 rule 2: names that AR, the host or the harness already sets, or that would change the
# harness's authority or its session as a whole. Kept in step with the reference page by a test
# that reads the list out of docs/reference/settings-json.md. It guards the user's own file
# against mistakes; it is no security boundary, because that file is the user's authority.
RESERVED_EXTRA_ARG_NAMES = frozenset(
    {
        # Set by the harness's spawn or by AR.
        "model",
        "fallback-model",
        "effort",
        "thinking",
        "max-thinking-tokens",
        "thinking-display",
        "betas",
        "permission-mode",
        "permission-prompt-tool",
        "resume",
        "continue",
        "session-id",
        "fork-session",
        "resume-session-at",
        "resume-drops-turn",
        "session-mirror",
        "no-session-persistence",
        "mcp-config",
        "strict-mcp-config",
        "setting-sources",
        "managed-settings",
        "channels",
        "allowedTools",
        "allowed-tools",
        "disallowedTools",
        "disallowed-tools",
        "tools",
        "agent",
        "input-format",
        "output-format",
        "include-partial-messages",
        "include-hook-events",
        "json-schema",
        "verbose",
        "debug",
        "debug-file",
        "debug-to-stderr",
        "hard-fail",
        "max-turns",
        "max-budget-usd",
        "task-budget",
        "plugin-dir-no-mcp",
        "workload",
        "replay-user-messages",
        # Changing the harness's authority or its session as a whole.
        "dangerously-skip-permissions",
        "allow-dangerously-skip-permissions",
        "permission-prompts",
        "print",
        "settings",
        "add-dir",
        "agents",
        "plugin-dir",
        "plugin-url",
        "system-prompt",
        "system-prompt-file",
        "append-system-prompt",
        "append-system-prompt-file",
        "system-prompt-snapshot",
        "remote-control",
        "bare",
        "safe-mode",
        "restricted",
        "worktree",
        "tmux",
        "cloud",
        "teleport",
        "bg",
        "background",
        "ide",
        "brief",
        "from-pr",
        "file",
        "desktop",
        "environment",
        "disable-slash-commands",
        "exclude-dynamic-system-prompt-sections",
        "forward-subagent-text",
    }
)

# R71 rule 20: unknown features carry permission authority until explicitly classified.
KNOWN_ROLE_KNOB_FIELDS = KNOWN_ROLE_LAUNCH_FIELDS | {"stepUp"}
NON_PERMISSION_FEATURES = frozenset({"service_tier", "fast_mode"})


def role_feature_values(knobs: RoleKnobs, _source: str) -> dict[str, str | bool]:
    values = dict(knobs.feature_values)
    if knobs.service_tier:
        # Choice ids and labels are resolved by the fresh Paseo catalog at launch.
        # Settings parsing cannot decide that two different spellings conflict.
        values["service_tier"] = knobs.service_tier
    return values


KNOWN_CONCURRENCY_FIELDS = frozenset({"maxParallelMasters", "maxParallelLeaves", "maxSubAgents"})
KNOWN_SPAWN_FIELDS = frozenset({"harness"})
# MIK-R117: where the settings name no role-message limit, one text holds this
# many characters. The message file itself has no limit.
DEFAULT_ROLE_MESSAGE_LIMIT = 1000

# The review budget is a tunable orchestration preference (MIK-R116): a review
# takes as many rounds without an approval as ``orchestration.loops.defaults.maxRounds``
# names, and any positive whole number is taken. Where the settings name no number,
# the limit is DEFAULT_LOOP_MAX_ROUNDS.
DEFAULT_LOOP_MAX_ROUNDS = 5
DEFAULT_REVIEWER_REUSE = "delta-verify"
DEFAULT_LOOP_PER_LEVEL: dict[str, str] = {
    "leaf": "scored",
    "master": "seam-required",
}


@dataclass(frozen=True)
class LoopComplexity:
    """The complexity thresholds mapping the dispatch-time score to loop tiers."""

    full_loop_at: str = "high"
    builder_at: str = "medium"


@dataclass(frozen=True)
class LoopDefaults:
    """``orchestration.loops.defaults`` -- round cap, reviewer reuse, tier thresholds."""

    max_rounds: int = DEFAULT_LOOP_MAX_ROUNDS
    reviewer_reuse: str = DEFAULT_REVIEWER_REUSE
    complexity: LoopComplexity = field(default_factory=LoopComplexity)


@dataclass(frozen=True)
class LoopSettings:
    """``orchestration.loops`` -- the three-party-loop knobs (L12 schema).

    ``per_level`` maps level -> loop posture (loop postures are model-interpreted
    doctrine names, validated as non-empty strings, not a closed set);
    ``per_master`` maps a master task name -> sparse per-level overrides.
    The knobs govern the LOOP only: the master-exit SEAM gate is unconditional.
    """

    defaults: LoopDefaults = field(default_factory=LoopDefaults)
    per_level: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_LOOP_PER_LEVEL))
    per_master: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class RoleChoiceOrigin:
    """Internal provenance from the loader's exact layer reads, never a settings key."""

    source: str
    key: str
    provider: str | None
    model: str | None
    precedence: int


@dataclass(frozen=True)
class ExtraArgument:
    """One extra harness argument as the settings state it, with the key and file that state it.

    ``value`` is the flag's value (sent as ``--name value``), ``None`` for the bare flag, or
    ``False`` for an entry that removes a name inherited from a lower layer and is never sent.
    """

    name: str
    value: str | bool | None
    key: str
    source: str


@dataclass(frozen=True)
class RoleKnobs:
    """One role's knob overrides (``orchestration.roles.<role>``); ``None`` = role-file default.

    ``harness``/``model``/``effort`` are free strings HERE. A launch validates provider and model
    choices against the host's catalog. ``extra_args`` keeps each layer's ``false`` marker until a
    launch lays the role entry over the harness entry (MIK-R192).
    """

    harness: str | None = None
    model: str | None = None
    effort: str | None = None
    service_tier: str | None = None
    mode: str | None = None
    feature_values: dict[str, str | bool] = field(default_factory=dict)
    notes: str | None = None
    extra_args: dict[str, str | bool | None] = field(default_factory=dict)
    origins: dict[str, RoleChoiceOrigin] = field(default_factory=dict, compare=False, repr=False)
    step_up: RoleStepUp | None = None


@dataclass(frozen=True)
class RoleStepUp:
    """One user-owned alternative; counted roles default to three failed review rounds."""

    choices: RoleKnobs
    after_tries: int | None = None
    source: str = "role settings"
    key: str = "stepUp"


def require_distinct_step_up(knobs: RoleKnobs, spawn_harness: str | None = None) -> None:
    """Compare the effective role row with its normalized, same-scope alternative."""
    step = knobs.step_up
    if step is None:
        return
    choices = step.choices
    base = {key: getattr(knobs, key) for key in ("harness", "model", "effort", "mode", "notes")}
    base["harness"] = knobs.harness or spawn_harness
    if any(
        getattr(choices, key) is not None and getattr(choices, key) != value
        for key, value in base.items()
    ):
        return
    base_features = role_feature_values(knobs, f"{step.source}: {step.key}")
    selected_features = dict(choices.feature_values or knobs.feature_values)
    tier = choices.service_tier or (
        knobs.service_tier if "service_tier" not in choices.feature_values else None
    )
    if tier:
        selected_features["service_tier"] = tier
    if selected_features != base_features:
        return
    raise AgenticSettingsError(
        f"{step.key} must name choices different from the effective role's own: {step.source}"
    )


@dataclass(frozen=True)
class ConcurrencySettings:
    """``orchestration.concurrency`` caps; ``None`` = uncapped (the default)."""

    max_parallel_masters: int | None = None
    max_parallel_leaves: int | None = None
    max_sub_agents: int | None = None


@dataclass(frozen=True)
class LandingSettings:
    """``orchestration.landing`` -- the landing commit-check knobs (MIK-R152).

    ``commit_check_timeout_seconds`` bounds one pre-commit hook run at a landing
    (MIK-R152 rule 6); where the settings name none, the default holds.
    """

    commit_check_timeout_seconds: int = DEFAULT_COMMIT_CHECK_TIMEOUT_SECONDS


@dataclass(frozen=True)
class QualityGateSettings:
    """``orchestration.qualityGate`` -- the full quality gate's resource and pre-PR knobs.

    The repository profile owns its executor adapter. ``memory_cap_bytes=None`` leaves
    the full adapter under its runtime's host-managed RAM and swap policy. An explicit
    value is passed through the declared adapter contract. Targeted leaf runs never use it.
    ``master_full_check`` is user-layer only and defaults to ``False``; when ``True``,
    pre-PR and final master landings require an attested isolated Dagger full run (L92-R1).
    """

    memory_cap_bytes: int | None = None
    master_full_check: bool = False


@dataclass(frozen=True)
class CuratorProfileSettings:
    """One ``orchestration.curatorPipeline.profiles.<name>`` entry, as the kernel parsed it.

    The shape carries the union of both backend kinds; ``kind`` says which fields apply, and the
    parser refuses a field of the other kind. It is kernel-local on purpose: the settings family
    must not import ``models.curation_pipeline``, and the factory adapts this value at its rank.
    """

    kind: str
    harness: str | None = None
    model: str | None = None
    effort: str | None = None
    max_context: int | None = None
    reuse_session: bool = True
    harness_overhead_tokens: int = DEFAULT_HARNESS_OVERHEAD_TOKENS
    max_message_chars: int | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    base_url: str | None = None
    max_tokens: int | None = None
    max_items_per_batch: int | None = None
    api_key_env: str | None = None
    extra_body: dict[str, Any] = field(default_factory=dict)
    structured_output: str = DEFAULT_STRUCTURED_OUTPUT

    @property
    def effective_max_tokens(self) -> int:
        if self.max_tokens is not None:
            return self.max_tokens
        if self.max_context is None:
            return DEFAULT_SMALL_CONTEXT_MAX_TOKENS
        overhead = self.harness_overhead_tokens if self.kind == "host_seat" else 0
        return default_max_tokens_for_context(self.max_context, overhead_tokens=overhead)


@dataclass(frozen=True)
class KernelCuratorPipelineSettings:
    """``orchestration.curatorPipeline``: the default profile name and every named profile.

    Kernel-local by design: the settings family must not import ``models.curation_pipeline``, so
    the profile values stay ``CuratorProfileSettings`` and the factory adapts them at its rank.
    The ``Kernel`` prefix keeps this struct distinct from the served
    ``models.curation_pipeline.CuratorPipelineSettings`` in a stack trace.
    """

    default_profile: str | None = None
    profiles: dict[str, CuratorProfileSettings] = field(default_factory=dict)


@dataclass(frozen=True)
class AgenticSettings:
    """The merged, typed agentic settings for one read (global <- local)."""

    gate_policy: GatePolicy = DEFAULT_GATE_POLICY
    require_reviewer_verdict_at_seams: bool = False
    # Whether a settings file (not the default) set gateDelegation -- the
    # boot-snapshot consumer uses this to decide legacy-fallback handling.
    gate_delegation_configured: bool = False
    loops: LoopSettings = field(default_factory=LoopSettings)
    roles: dict[str, RoleKnobs] = field(default_factory=dict)
    # 260703-L16 (ruling 2026-07-07T08:15): per-LEVEL role-knob overrides -- the L12 doctrine's
    # per-level agent sets, expressible at last. ``roles`` stays the flat DEFAULTS; each
    # ``roles_per_level[level][role]`` deep-merges over the flat default at leaf-key granularity
    # (see :meth:`resolved_role_knobs`). Level vocabulary matches ``loops.perLevel``.
    roles_per_level: dict[str, dict[str, RoleKnobs]] = field(default_factory=dict)
    concurrency: ConcurrencySettings = field(default_factory=ConcurrencySettings)
    landing: LandingSettings = field(default_factory=LandingSettings)
    quality_gate: QualityGateSettings = field(default_factory=QualityGateSettings)
    # The user's named curated-pipeline backends (user-layer only: the loader refuses the block
    # in a repository-authored layer before this value is built).
    curator_pipeline: KernelCuratorPipelineSettings = field(
        default_factory=KernelCuratorPipelineSettings
    )
    # MIK-R192: the extra harness arguments stated for every role of one harness, keyed by harness
    # id and then by flag name, each with the key and file that state it.
    harness_extra_args: dict[str, dict[str, ExtraArgument]] = field(default_factory=dict)
    # MIK-R117: the bound on the characters of one role_message text, read per
    # call so a changed number holds for the next call without a restart.
    role_message_limit: int = DEFAULT_ROLE_MESSAGE_LIMIT
    spawn_harness: str | None = None
    # The EFFECTIVE harness ids: the builtin ones, then each id ``orchestration.harnesses`` adds.
    harness_ids: tuple[str, ...] = HARNESS_IDS
    # MIK-R113 rule 4: the keys the merged files hold that are no longer read, as dotted names.
    unused_keys: tuple[str, ...] = ()
    # The settings files that existed and were merged, global first.
    sources: tuple[Path, ...] = ()

    def role_knobs(self, role: str) -> RoleKnobs:
        return self.roles.get(canonical_role(role), RoleKnobs())

    def resolved_role_knobs(self, role: str, level: str = "leaf") -> RoleKnobs:
        """The effective knobs for ``role`` dispatched at ``level`` (260703-L16).

        The per-level override deep-merges over the flat role default at leaf-key granularity: an
        unset override field inherits the default (harness inherited unless overridden), a set one
        replaces it. Because
        both families were already merged local-over-global per file layer, this realizes the full
        dispatch chain: repo-local level override > global level override > repo-local role
        default > global role default.
        """
        role = canonical_role(role)
        base = self.roles.get(role, RoleKnobs())
        override = self.roles_per_level.get(level, {}).get(role)
        if override is None:
            require_distinct_step_up(base, self.spawn_harness)
            return base
        if role == "curator" and override.harness == CURATOR_PIPELINE_HARNESS:
            merged = (
                overlay_role_knobs(base, override)
                if base.harness == CURATOR_PIPELINE_HARNESS
                else override
            )
            require_distinct_step_up(merged, self.spawn_harness)
            return merged
        resolved = overlay_role_knobs(base, override)
        require_distinct_step_up(resolved, self.spawn_harness)
        return resolved


def overlay_role_knobs(base: RoleKnobs, override: RoleKnobs) -> RoleKnobs:
    """``override`` laid over ``base`` field by field: an unset field takes the base's value.

    Each field keeps its own origin, so a choice taken from ``base`` stays bound to the provider
    of the row that authored it rather than being read as the override's.
    """

    return RoleKnobs(
        harness=override.harness or base.harness,
        model=override.model or base.model,
        effort=override.effort or base.effort,
        service_tier=override.service_tier or base.service_tier,
        mode=override.mode or base.mode,
        feature_values={**base.feature_values, **override.feature_values},
        notes=override.notes or base.notes,
        extra_args={**base.extra_args, **override.extra_args},
        origins={**base.origins, **override.origins},
        step_up=override.step_up or base.step_up,
    )


def agentic_settings_path(root: Path) -> Path:
    """The repository-local agentic settings file; never the user's layer."""
    return root / "system" / "settings.json"


def user_agentic_settings_path() -> Path:
    """The user's single settings file, independent of the working directory."""
    try:
        return user_settings_path()
    except UserSettingsLocationError as error:
        raise AgenticSettingsError(str(error)) from error


def agentic_settings_upgrade_command(coordination_root: Path) -> str:
    return settings_upgrade_command(coordination_root)


def require_user_agentic_settings_path(coordination_root: Path) -> Path:
    """Apply the location guard through the settings loader's recorded reads."""
    try:
        return require_user_settings_path(coordination_root, observed_path_exists)
    except UserSettingsLocationError as error:
        raise AgenticSettingsError(str(error)) from error


def default_agentic_settings_seed() -> dict[str, Any]:
    """Reference representation of built-in agentic defaults for inspection and fixtures.

    No installer or setup writer consumes this helper; absent knobs use the
    dataclass/parser defaults. The setup interview writes chosen preferences. No spawn harness preference is seeded --
    the spawn seam stays detection-gated until a preference is configured.
    """
    return {
        "$comment": (
            "Agentic orchestration settings (GLOBAL layer). Schema: agents-remember "
            "docs/reference/settings-json.md (Agentic Settings). Repo-local overrides: "
            "<code-repo>/system/settings.json. Unknown orchestration.* keys fail loud."
        ),
        "version": 1,
        "orchestration": {
            "gateDelegation": {"policy": "all-human"},
            "loops": {
                "defaults": {
                    "maxRounds": DEFAULT_LOOP_MAX_ROUNDS,
                    "reviewerReuse": DEFAULT_REVIEWER_REUSE,
                    "complexity": {"fullLoopAt": "high", "builderAt": "medium"},
                },
                "perLevel": {
                    level: {"loop": posture} for level, posture in DEFAULT_LOOP_PER_LEVEL.items()
                },
            },
        },
    }


def default_agentic_settings_seed_text() -> str:
    return json.dumps(default_agentic_settings_seed(), indent=2) + "\n"


def merge_settings(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Deep merge at leaf-key granularity: object leaves recurse, everything else
    (scalars AND arrays) is REPLACED by the override."""
    merged = dict(base)
    for key, value in override.items():
        prior = merged.get(key)
        if isinstance(prior, dict) and isinstance(value, dict):
            merged[key] = merge_settings(prior, value)
        else:
            merged[key] = value
    return merged


def unused_orchestration_keys(raw: dict[str, Any]) -> tuple[str, ...]:
    """The keys of one validated ``orchestration`` block that are no longer read, dotted."""
    names = [f"orchestration.{key}" for key in sorted(UNUSED_ORCHESTRATION_FIELDS & raw.keys())]
    for harness_id, entry in raw.get("harnesses", {}).items():
        owner = f"orchestration.harnesses.{harness_id}"
        names.extend(f"{owner}.{key}" for key in sorted(UNUSED_HARNESS_ENTRY_FIELDS & entry.keys()))
    role_tables = [("orchestration.roles", raw.get("roles", {}))]
    role_tables.extend(
        (f"orchestration.rolesPerLevel.{level}", roles)
        for level, roles in raw.get("rolesPerLevel", {}).items()
    )
    for owner, roles in role_tables:
        for role, knobs in roles.items():
            if role in UNUSED_ROLES:
                names.append(f"{owner}.{role}")
                continue
            names.extend(
                f"{owner}.{role}.{key}" for key in sorted(UNUSED_ROLE_KNOB_FIELDS & knobs.keys())
            )
    loops = raw.get("loops") or {}
    level_tables = [("orchestration.loops.perLevel", loops.get("perLevel") or {})]
    level_tables.extend(
        (f"orchestration.loops.perMaster.{master}", levels)
        for master, levels in (loops.get("perMaster") or {}).items()
    )
    for owner, levels in level_tables:
        if levels is not None and levels.get("portfolio", {}).get("loop") == "strategist":
            names.append(f"{owner}.portfolio.loop")
    return tuple(names)


def _refuse_unknown(raw: dict[str, Any], known: frozenset[str], owner: str, source: str) -> None:
    unknown = sorted(set(raw) - known)
    if unknown:
        unknown_text = ", ".join(unknown)
        allowed = ", ".join(sorted(known))
        raise AgenticSettingsError(
            f"unsupported {owner} setting(s): {unknown_text}; allowed: {allowed}; "
            f"offending file: {source}"
        )


# 260731-EFA-L7 R10: verbatim L7 split; unchanged branch, out of this leaf's behavior scope (mcp/src/agents_remember/kernel/_agentic_settings_core.py:433).
def _require_object(raw: object, owner: str, source: str) -> dict[str, Any]:  # pragma: no cover
    if not isinstance(raw, dict):
        raise AgenticSettingsError(f"{owner} must be an object: {source}")
    return raw


# 260731-EFA-L7 R10: verbatim L7 split; unchanged branch, out of this leaf's behavior scope (mcp/src/agents_remember/kernel/_agentic_settings_core.py:439).
def _require_string(raw: object, owner: str, source: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise AgenticSettingsError(f"{owner} must be a non-empty string: {source}")
    return raw


def _require_positive_int(raw: object, owner: str, source: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise AgenticSettingsError(f"{owner} must be a positive integer: {source}")
    return raw


def _require_harness_id(
    raw: object,
    owner: str,
    source: str,
    harness_ids: tuple[str, ...] | None,
    *,
    allow_curator_pipeline: bool = False,
) -> str:
    """A harness reference: shape-checked always, membership-checked against the EFFECTIVE id set.

    ``harness_ids`` is the effective id set (builtin, then ``orchestration.harnesses``);
    ``None`` skips membership -- the per-file (non-strict) pass, where the other layer may declare
    the id. ``curator-pipeline`` is admitted only when ``allow_curator_pipeline`` is true
    (user-layer ``roles.curator.harness`` and ``rolesPerLevel.*.curator.harness``), never in
    global ``HARNESS_IDS``.
    """
    value = _require_string(raw, owner, source)
    if value == CURATOR_PIPELINE_HARNESS:
        if allow_curator_pipeline:
            return value
        raise AgenticSettingsError(
            f"{owner} cannot use {CURATOR_PIPELINE_HARNESS!r}; it is admitted only on "
            f"user-layer orchestration.roles.curator.harness and "
            f"orchestration.rolesPerLevel.*.curator.harness: {source}"
        )
    if harness_ids is not None and value not in harness_ids:
        allowed = ", ".join(harness_ids)
        raise AgenticSettingsError(
            f"{owner} must be a builtin harness id or an orchestration.harnesses-defined id "
            f"({allowed}), got {value!r}: {source}"
        )
    return value
