"""Per-row live catalog checks and per-request selected-model memo for candidate settings."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from agents_remember.kernel._agentic_settings_core import CURATOR_PIPELINE_HARNESS
from agents_remember.kernel.primitives.named_choices import named as match_choice
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.settings.ports import SettingsHostPort
from agents_remember.models.settings.responses import DependentClearDTO, SettingsIssueDTO


class ModelOptionsMemo:
    """Per-request memo of selected-model feature options (no cross-request caching)."""

    def __init__(
        self,
        config: McpRuntimeConfig,
        host_adapter: SettingsHostPort,
        *,
        host_online: bool,
    ) -> None:
        self._config = config
        self._host = host_adapter
        self._host_online = host_online
        self._cache: dict[tuple[str, str], dict[str, Any] | None] = {}

    def resolve(self, agent_id: str, model: dict[str, Any] | None) -> dict[str, Any] | None:
        if model is None:
            return None
        if part_known(model, "features") and part_known(model, "serviceTiers"):
            return model
        if not self._host_online:
            return model
        key = (agent_id, str(model["id"]))
        if key not in self._cache:
            self._cache[key] = self._host.read_model_options(self._config, key[0], key[1])
        fetched = self._cache[key]
        if fetched is None:
            return model
        return {
            **model,
            **fetched,
            "discovery": {**model.get("discovery", {}), **(fetched.get("discovery") or {})},
        }


@dataclass(frozen=True, slots=True)
class CatalogView:
    """Read-only catalog snapshot passed into per-row catalog checks."""

    agents: tuple[dict[str, Any], ...]
    providers_known: bool
    memo: ModelOptionsMemo


@dataclass(slots=True)
class CatalogSink:
    """Mutable collector for catalog errors, non-blocking warnings, and dependent clears."""

    errors: list[SettingsIssueDTO]
    warnings: list[SettingsIssueDTO]
    clears: list[DependentClearDTO]

    def record(self, *, active: bool, path: str, code: str, message: str) -> None:
        target = self.errors if active else self.warnings
        target.append(
            SettingsIssueDTO(
                path=path,
                code=code,
                message=message,
                severity="error" if active else "warning",
            )
        )


@dataclass(frozen=True, slots=True)
class FeatureCheck:
    """Parameters for validating one feature or service-tier selection."""

    key: str
    value: Any
    field_path: str
    changed: bool
    scope_changed: bool


@dataclass(frozen=True, slots=True)
class RowCheckInput:
    """Inputs describing one role, per-level role, or step-up row for catalog validation."""

    prefix: str
    role: str
    base_row: Mapping[str, Any]
    cand_row: Mapping[str, Any]
    base_harness: str | None
    cand_harness: str | None
    base_inherited_model: str | None = None
    inherited_model: str | None = None
    is_step_up: bool = False


class RowCatalogChecker:
    """Validate one role, level, or step-up row against the live catalog snapshot."""

    def __init__(self, view: CatalogView, sink: CatalogSink) -> None:
        self._agents = view.agents
        self._providers_known = view.providers_known
        self._memo = view.memo
        self._sink = sink

    def check_row(self, item: RowCheckInput) -> None:
        if not item.cand_row or (
            item.cand_harness == CURATOR_PIPELINE_HARNESS and not item.is_step_up
        ):
            return
        harness_changed = str_eq_ci(item.cand_harness, item.base_harness) is False
        direct_harness = opt_str(item.cand_row.get("harness"))
        agent = self._check_harness(item, direct_harness, harness_changed)
        if agent is None:
            return
        self._check_mode(item, agent)
        model_info = self._check_model(item, agent, harness_changed)
        if model_info is None:
            return
        model_row, model_changed = model_info
        self._check_effort(item, agent, model_row, harness_changed or model_changed)
        self._check_features(item, agent, model_row, harness_changed or model_changed)

    def _check_harness(
        self, item: RowCheckInput, direct_harness: str | None, harness_changed: bool
    ) -> dict[str, Any] | None:
        if item.cand_harness is None or not self._providers_known:
            return None
        matched = match_choice(self._agents, item.cand_harness)
        if matched is not None:
            return matched
        if direct_harness is not None:
            base_direct = opt_str(item.base_row.get("harness"))
            active = harness_changed or (str_eq_ci(direct_harness, base_direct) is False)
            self._sink.record(
                active=active,
                path=f"{item.prefix}.harness",
                code="harness-not-offered",
                message=f"Host does not offer harness {direct_harness!r}.",
            )
        return None

    def _check_mode(self, item: RowCheckInput, agent: dict[str, Any]) -> None:
        mode = opt_str(item.cand_row.get("mode"))
        if mode is None or agent.get("modesKnown") is False:
            return
        if match_choice(agent.get("modes", []), mode) is None:
            self._sink.warnings.append(
                SettingsIssueDTO(
                    path=f"{item.prefix}.mode",
                    code="mode-unlisted-passthrough",
                    message=(
                        f"Mode {mode!r} is not listed by {agent['id']!r}; it will be passed "
                        "through to the host as named."
                    ),
                    severity="warning",
                )
            )

    def _check_model(
        self, item: RowCheckInput, agent: dict[str, Any], harness_changed: bool
    ) -> tuple[dict[str, Any] | None, bool] | None:
        cand_model = opt_str(item.cand_row.get("model"))
        base_model = opt_str(item.base_row.get("model"))
        effective_base_model = base_model or item.base_inherited_model
        effective_model = cand_model or item.inherited_model
        own_model_changed = str_eq_ci(cand_model, base_model) is False
        model_changed = str_eq_ci(effective_model, effective_base_model) is False
        if effective_model is None:
            default_model = next(
                (row for row in agent.get("models", []) if row.get("isDefault")), None
            )
            return default_model, model_changed
        if agent.get("modelsKnown") is False:
            return None, model_changed
        matched = match_choice(agent.get("models", []), effective_model)
        if matched is None:
            if cand_model is not None:
                self._sink.record(
                    active=(own_model_changed or harness_changed),
                    path=f"{item.prefix}.model",
                    code="model-not-offered",
                    message=f"Host does not offer model {cand_model!r} for {agent['id']!r}.",
                )
            if harness_changed or model_changed:
                self._record_harness_switch_clears(
                    item, agent["id"], model_changed=own_model_changed
                )
            return None
        return matched, model_changed

    def _record_harness_switch_clears(
        self, item: RowCheckInput, agent_id: str, *, model_changed: bool
    ) -> None:
        cand_model = opt_str(item.cand_row.get("model"))
        if cand_model is not None and not model_changed:
            self._sink.clears.append(
                DependentClearDTO(
                    path=f"{item.prefix}.model",
                    reason=f"model {cand_model!r} is not offered by {agent_id!r}",
                )
            )
        cand_effort = opt_str(item.cand_row.get("effort"))
        if cand_effort is not None and str_eq_ci(cand_effort, opt_str(item.base_row.get("effort"))):
            self._sink.clears.append(
                DependentClearDTO(
                    path=f"{item.prefix}.effort",
                    reason=f"effort {cand_effort!r} depends on the previous harness/model",
                )
            )
        cand_tier = opt_str(item.cand_row.get("serviceTier"))
        if cand_tier is not None and str_eq_ci(
            cand_tier, opt_str(item.base_row.get("serviceTier"))
        ):
            self._sink.clears.append(
                DependentClearDTO(
                    path=f"{item.prefix}.serviceTier",
                    reason=f"serviceTier {cand_tier!r} depends on the previous harness/model",
                )
            )
        base_feats = as_dict(item.base_row.get("featureValues"))
        for key, value in sorted(as_dict(item.cand_row.get("featureValues")).items()):
            if base_feats.get(key) == value:
                self._sink.clears.append(
                    DependentClearDTO(
                        path=f"{item.prefix}.featureValues.{key}",
                        reason=f"feature {key!r} depends on the previous harness/model",
                    )
                )

    def _check_effort(
        self,
        item: RowCheckInput,
        agent: dict[str, Any],
        model_row: dict[str, Any] | None,
        scope_changed: bool,
    ) -> None:
        cand_effort = opt_str(item.cand_row.get("effort"))
        if cand_effort is None:
            return
        effort_changed = str_eq_ci(cand_effort, opt_str(item.base_row.get("effort"))) is False
        active = effort_changed or scope_changed
        effective_model = opt_str(item.cand_row.get("model")) or item.inherited_model
        if effective_model is None:
            self._sink.record(
                active=active,
                path=f"{item.prefix}.effort",
                code="effort-requires-model",
                message="An effort selection requires an explicit model selection.",
            )
            if scope_changed and not effort_changed:
                self._sink.clears.append(
                    DependentClearDTO(
                        path=f"{item.prefix}.effort",
                        reason="effort requires an explicit model selection",
                    )
                )
            return
        if model_row is None or not part_known(model_row, "efforts"):
            return
        if match_choice(model_row.get("efforts", []), cand_effort) is None:
            self._sink.record(
                active=active,
                path=f"{item.prefix}.effort",
                code="effort-not-offered",
                message=(
                    f"Host does not offer effort {cand_effort!r} for "
                    f"{agent['id']}/{model_row['id']}."
                ),
            )
            if scope_changed and not effort_changed:
                self._sink.clears.append(
                    DependentClearDTO(
                        path=f"{item.prefix}.effort",
                        reason=f"effort {cand_effort!r} is not offered for {model_row['id']!r}",
                    )
                )

    def _check_features(
        self,
        item: RowCheckInput,
        agent: dict[str, Any],
        model_row: dict[str, Any] | None,
        scope_changed: bool,
    ) -> None:
        cand_tier = opt_str(item.cand_row.get("serviceTier"))
        cand_feats = as_dict(item.cand_row.get("featureValues"))
        if cand_tier is None and not cand_feats:
            return
        resolved_model = self._memo.resolve(str(agent["id"]), model_row)
        if resolved_model is None:
            return
        offered = resolved_model.get("features", [])
        base_tier = opt_str(item.base_row.get("serviceTier"))
        base_feats = as_dict(item.base_row.get("featureValues"))

        self._check_service_tier_conflict(item, resolved_model, offered, cand_tier, cand_feats)
        if cand_tier is not None and part_known(resolved_model, "serviceTiers"):
            self._validate_one_feature(
                offered,
                FeatureCheck(
                    key="service_tier",
                    value=cand_tier,
                    field_path=f"{item.prefix}.serviceTier",
                    changed=str_eq_ci(cand_tier, base_tier) is False,
                    scope_changed=scope_changed,
                ),
            )
        for key, value in sorted(cand_feats.items()):
            part = "serviceTiers" if key == "service_tier" else "features"
            if not part_known(resolved_model, part):
                continue
            self._validate_one_feature(
                offered,
                FeatureCheck(
                    key=key,
                    value=value,
                    field_path=f"{item.prefix}.featureValues.{key}",
                    changed=base_feats.get(key) != value,
                    scope_changed=scope_changed,
                ),
            )

    def _check_service_tier_conflict(
        self,
        item: RowCheckInput,
        model: dict[str, Any],
        offered: list[dict[str, Any]],
        cand_tier: str | None,
        cand_feats: Mapping[str, Any],
    ) -> None:
        other = cand_feats.get("service_tier")
        if not cand_tier or not isinstance(other, str) or not part_known(model, "serviceTiers"):
            return
        definition = match_choice(offered, "service_tier")
        first_ok, first_id = feature_choice(definition, cand_tier)
        second_ok, second_id = feature_choice(definition, other)
        if first_ok and second_ok and first_id != second_id:
            self._sink.errors.append(
                SettingsIssueDTO(
                    path=f"{item.prefix}.serviceTier",
                    code="conflicting_service_tier",
                    message=(
                        f"{item.prefix}.serviceTier and {item.prefix}.featureValues.service_tier "
                        "name different service tiers"
                    ),
                    severity="error",
                )
            )

    def _validate_one_feature(self, offered: list[dict[str, Any]], check: FeatureCheck) -> None:
        definition = match_choice(offered, check.key)
        valid, _ = feature_choice(definition, check.value)
        if valid:
            return
        code = "service-tier-not-offered" if check.key == "service_tier" else "feature-not-offered"
        self._sink.record(
            active=(check.changed or check.scope_changed),
            path=check.field_path,
            code=code,
            message=f"Value {check.value!r} for {check.key!r} is not offered on this harness/model.",
        )
        if check.scope_changed and not check.changed:
            self._sink.clears.append(
                DependentClearDTO(
                    path=check.field_path,
                    reason=f"{check.key!r}={check.value!r} is not offered on the new harness/model",
                )
            )


def feature_choice(definition: dict[str, Any] | None, value: Any) -> tuple[bool, Any]:
    if definition is None:
        return False, value
    if definition.get("type") == "toggle":
        return isinstance(value, bool), value
    option = match_choice(definition.get("options", []), value) if isinstance(value, str) else None
    return option is not None, option["id"] if option is not None else value


def part_known(row: dict[str, Any] | None, part: str) -> bool:
    return row is not None and row.get("discovery", {}).get(part, {}).get("source") != "unknown"


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def str_eq_ci(left: str | None, right: str | None) -> bool:
    if left is None and right is None:
        return True
    if left is None or right is None:
        return False
    return left.casefold() == right.casefold()
