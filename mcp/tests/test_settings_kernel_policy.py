"""Unit tests for pure settings path-operation policy, verbatim patcher, and validation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from agents_remember.application.curation_pipeline.backends import token_gate
from agents_remember.errors import CurationBackendError
from agents_remember.kernel._agentic_settings_core import KNOWN_ROLES
from agents_remember.kernel.agentic_settings import validate_agentic_settings_layers
from agents_remember.kernel.settings import (
    EDITABLE_ROLES,
    EFFECTIVE_ROLE_LEVELS,
    MIN_PROMPT_BUDGET_TOKENS,
    PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS,
    PatchOperation,
    PatchRefusalError,
    RepoLayerInput,
    apply_settings_operations,
    check_curator_profile_references,
    compute_curator_prompt_budget,
    detect_deferred_extra_args_conflicts,
    extract_preserved_deferred_keys,
    has_empty_instruction_overwrite,
    validate_candidate_document,
    validate_operation_batch,
)
from agents_remember.models.role_identity import ROLE_LEVELS
from agents_remember.models.settings.requests import (
    SettingsCatalogRequestDTO,
    SettingsPatchOperationDTO,
    SettingsSaveRequestDTO,
    SettingsValidateRequestDTO,
)
from pydantic import ValidationError


def _op(op: str, path: list[str], value: Any = None) -> PatchOperation:
    if op == "set":
        return PatchOperation(op="set", path=tuple(path), value=value)
    return PatchOperation(op="remove", path=tuple(path))


def test_editable_roles_and_effective_levels_match_identity_registry() -> None:
    assert KNOWN_ROLES <= EDITABLE_ROLES
    assert "review-presenter" in EDITABLE_ROLES
    assert "consolidation-reviewer" in EDITABLE_ROLES
    for role, level in ROLE_LEVELS.items():
        expected = level if level in ("leaf", "master", "portfolio") else None
        assert EFFECTIVE_ROLE_LEVELS[role] == expected
    assert EFFECTIVE_ROLE_LEVELS["bootstrap"] is None
    assert EFFECTIVE_ROLE_LEVELS["review-presenter"] is None
    assert EFFECTIVE_ROLE_LEVELS["consolidation-reviewer"] == "leaf"


def test_allowlist_refuses_duplicates_overlaps_unknowns_and_nulls() -> None:
    with pytest.raises(PatchRefusalError) as dup:
        validate_operation_batch(
            [
                _op("set", ["orchestration", "roles", "worker", "harness"], "codex"),
                _op("set", ["orchestration", "roles", "worker", "harness"], "claude"),
            ]
        )
    assert dup.value.code == "duplicate-operation-path"

    with pytest.raises(PatchRefusalError) as overlap:
        validate_operation_batch(
            [
                _op("set", ["orchestration", "roles", "worker", "stepUp"], {"harness": "codex"}),
                _op("set", ["orchestration", "roles", "worker", "stepUp", "model"], "gpt-5"),
            ]
        )
    assert overlap.value.code == "overlapping-operation-path"

    with pytest.raises(PatchRefusalError) as null_err:
        validate_operation_batch([_op("set", ["orchestration", "roles", "worker", "model"], None)])
    assert null_err.value.code == "null-value-forbidden"

    with pytest.raises(PatchRefusalError) as remove_val:
        validate_operation_batch(
            [
                PatchOperation(
                    op="remove", path=("orchestration", "roles", "worker", "model"), value="x"
                )
            ]
        )
    assert remove_val.value.code == "remove-value-forbidden"

    for forbidden in (
        ["languages", "python"],
        ["orchestration", "gateDelegation"],
        ["orchestration", "concurrency", "maxParallelLeaves"],
        ["orchestration", "roles", "strategist", "harness"],
        ["orchestration", "roles", "worker", "unknownField"],
    ):
        with pytest.raises(PatchRefusalError) as err:
            validate_operation_batch([_op("set", forbidden, "x")])
        assert err.value.code == "path-not-allowlisted"


def test_role_specific_step_up_after_tries_and_level_constraints() -> None:
    with pytest.raises(PatchRefusalError) as cap_step:
        validate_operation_batch(
            [
                _op(
                    "set",
                    ["orchestration", "roles", "review-presenter", "stepUp"],
                    {"harness": "codex"},
                )
            ]
        )
    assert cap_step.value.code == "step-up-forbidden-on-capability"

    with pytest.raises(PatchRefusalError) as uncounted:
        validate_operation_batch(
            [_op("set", ["orchestration", "roles", "reviewer", "stepUp", "afterTries"], 2)]
        )
    assert uncounted.value.code == "after-tries-not-counted-role"

    validate_operation_batch(
        [_op("set", ["orchestration", "roles", "worker", "stepUp", "afterTries"], 3)]
    )

    with pytest.raises(PatchRefusalError) as pipe_worker:
        validate_operation_batch(
            [_op("set", ["orchestration", "roles", "worker", "harness"], "curator-pipeline")]
        )
    assert pipe_worker.value.code == "curator-pipeline-forbidden"

    with pytest.raises(PatchRefusalError) as pipe_step:
        validate_operation_batch(
            [
                _op(
                    "set",
                    ["orchestration", "roles", "curator", "stepUp", "harness"],
                    "curator-pipeline",
                )
            ]
        )
    assert pipe_step.value.code == "curator-pipeline-forbidden"

    with pytest.raises(PatchRefusalError) as step_extra:
        validate_operation_batch(
            [
                _op(
                    "set",
                    ["orchestration", "roles", "worker", "stepUp"],
                    {"harness": "claude", "extraArgs": {"verbose": None}},
                )
            ]
        )
    assert step_extra.value.code == "step-up-extra-args-forbidden"

    for bad_level in (
        ["orchestration", "rolesPerLevel", "portfolio", "worker", "harness"],
        ["orchestration", "rolesPerLevel", "leaf", "manager", "harness"],
        ["orchestration", "rolesPerLevel", "leaf", "bootstrap", "harness"],
        ["orchestration", "rolesPerLevel", "leaf", "review-presenter", "harness"],
    ):
        with pytest.raises(PatchRefusalError) as err:
            validate_operation_batch([_op("set", bad_level, "codex")])
        assert err.value.code == "path-not-allowlisted"

    validate_operation_batch(
        [
            _op(
                "set",
                ["orchestration", "rolesPerLevel", "leaf", "consolidation-reviewer", "harness"],
                "codex",
            ),
            _op("set", ["orchestration", "rolesPerLevel", "master", "manager", "harness"], "codex"),
            _op(
                "set",
                ["orchestration", "rolesPerLevel", "portfolio", "architect", "harness"],
                "claude",
            ),
        ]
    )


def test_request_dtos_forbid_extra_fields_and_full_documents() -> None:
    with pytest.raises(ValidationError):
        SettingsSaveRequestDTO.model_validate(
            {
                "expectedEtag": "abc",
                "operations": [],
                "bypassCatalog": True,
            }
        )
    with pytest.raises(ValidationError):
        SettingsValidateRequestDTO.model_validate(
            {
                "expectedEtag": None,
                "operations": [],
                "document": {"orchestration": {}},
            }
        )
    with pytest.raises(ValidationError):
        SettingsCatalogRequestDTO.model_validate({"savedOnly": True, "extraField": 1})
    with pytest.raises(ValidationError):
        SettingsPatchOperationDTO.model_validate(
            {"op": "set", "path": ["orchestration", "roleMessageLimit"], "value": None}
        )
    with pytest.raises(ValidationError):
        SettingsPatchOperationDTO.model_validate(
            {"op": "remove", "path": ["orchestration", "roleMessageLimit"], "value": 100}
        )


def test_patcher_preserves_untouched_keys_and_prunes_empty_parents_without_null() -> None:
    base: dict[str, Any] = {
        "$comment": "keep me verbatim",
        "version": 1,
        "$rolesClaude": {"note": "preset"},
        "languages": {"python": {"enabled": True}},
        "onboarding": {"skip": False},
        "crossRepo": {"allowed": ["other"]},
        "landing": {"strategy": "rebase"},
        "orchestration": {
            "agentNotifier": {"enabled": False},
            "concurrency": {"maxParallelLeaves": 4},
            "gateDelegation": {"enabled": True},
            "loops": {
                "defaults": {"maxRounds": 5},
                "perLevel": {"leaf": "scored"},
                "perMaster": {"sample": {"leaf": "full"}},
            },
            "harnesses": {
                "custom-claude": {"name": "Custom", "command": "claude", "extraArgs": {"a": None}}
            },
            "roles": {
                "strategist": {"harness": "claude"},
                "worker": {"harness": "claude", "model": "opus", "extraArgs": {"verbose": None}},
                "reviewer": {"harness": "codex"},
            },
        },
    }
    result = apply_settings_operations(
        base,
        [
            _op("set", ["orchestration", "loops", "defaults", "maxRounds"], 7),
            _op("remove", ["orchestration", "roles", "reviewer", "harness"]),
            _op("set", ["orchestration", "harnesses", "custom-claude"], {}),
            _op("set", ["orchestration", "harnesses", "fresh-custom"], {}),
        ],
    )
    doc = result.document
    assert doc["$comment"] == "keep me verbatim"
    assert doc["version"] == 1
    assert doc["$rolesClaude"] == {"note": "preset"}
    assert doc["languages"] == {"python": {"enabled": True}}
    assert doc["onboarding"] == {"skip": False}
    assert doc["crossRepo"] == {"allowed": ["other"]}
    assert doc["landing"] == {"strategy": "rebase"}
    orch = doc["orchestration"]
    assert orch["agentNotifier"] == {"enabled": False}
    assert orch["concurrency"] == {"maxParallelLeaves": 4}
    assert orch["gateDelegation"] == {"enabled": True}
    assert orch["loops"]["defaults"]["maxRounds"] == 7
    assert orch["loops"]["perLevel"] == {"leaf": "scored"}
    assert orch["loops"]["perMaster"] == {"sample": {"leaf": "full"}}
    assert orch["roles"]["strategist"] == {"harness": "claude"}
    assert orch["roles"]["worker"]["extraArgs"] == {"verbose": None}
    assert "reviewer" not in orch["roles"]
    # Existing harness inert/extraArgs fields stay intact while new custom harness keeps {}.
    assert orch["harnesses"]["custom-claude"] == {
        "name": "Custom",
        "command": "claude",
        "extraArgs": {"a": None},
    }
    assert orch["harnesses"]["fresh-custom"] == {}
    assert all(val is not None for val in orch.values())
    assert all(val is not None for val in orch["roles"].values())


def test_patcher_prunes_all_empty_ancestors_without_leaving_null_families() -> None:
    base = {
        "orchestration": {
            "roleMessageLimit": 1200,
            "qualityGate": {"memoryCapBytes": 1024},
            "landing": {"commitCheckTimeoutSeconds": 30},
            "roles": {"worker": {"harness": "codex"}},
        }
    }
    result = apply_settings_operations(
        base,
        [
            _op("remove", ["orchestration", "roleMessageLimit"]),
            _op("remove", ["orchestration", "qualityGate", "memoryCapBytes"]),
            _op("remove", ["orchestration", "landing", "commitCheckTimeoutSeconds"]),
            _op("remove", ["orchestration", "roles", "worker", "harness"]),
        ],
    )
    assert result.document == {}

    with pytest.raises(PatchRefusalError) as harness_err:
        apply_settings_operations(
            {"orchestration": {"harnesses": {"custom": {"extraArgs": {"x": None}}}}},
            [_op("remove", ["orchestration", "harnesses", "custom"])],
        )
    assert harness_err.value.code == "harness-has-extra-args"


def test_system_specialist_alias_preserved_until_investigator_is_edited(tmp_path: Path) -> None:
    base = {
        "orchestration": {
            "roles": {
                "system-specialist": {"harness": "claude", "model": "sonnet"},
                "worker": {"harness": "codex"},
            },
            "rolesPerLevel": {
                "portfolio": {
                    "system-specialist": {"effort": "high"},
                }
            },
        }
    }
    # Editing worker leaves system-specialist untouched in both mappings.
    untouched = apply_settings_operations(
        base, [_op("set", ["orchestration", "roles", "worker", "model"], "gpt-5")]
    )
    assert "system-specialist" in untouched.document["orchestration"]["roles"]
    assert "investigator" not in untouched.document["orchestration"]["roles"]
    assert "system-specialist" in untouched.document["orchestration"]["rolesPerLevel"]["portfolio"]
    # Pure validation succeeds cleanly without alias warnings.
    validation = validate_candidate_document(base, untouched.document, tmp_path / "settings.json")
    assert validation.field_errors == ()

    # Editing investigator normalizes system-specialist -> investigator cleanly in each edited map.
    edited = apply_settings_operations(
        base,
        [
            _op("set", ["orchestration", "roles", "investigator", "model"], "opus"),
            _op(
                "set",
                ["orchestration", "rolesPerLevel", "portfolio", "investigator", "effort"],
                "max",
            ),
        ],
    )
    roles = edited.document["orchestration"]["roles"]
    assert "system-specialist" not in roles
    assert roles["investigator"] == {"harness": "claude", "model": "opus"}
    portfolio = edited.document["orchestration"]["rolesPerLevel"]["portfolio"]
    assert "system-specialist" not in portfolio
    assert portfolio["investigator"] == {"effort": "max"}

    # Conflicting pre-existing dual keys fail cleanly rather than dropping data.
    conflicting = {
        "orchestration": {
            "roles": {
                "system-specialist": {"harness": "claude"},
                "investigator": {"harness": "codex"},
            }
        }
    }
    with pytest.raises(PatchRefusalError) as err:
        apply_settings_operations(
            conflicting, [_op("set", ["orchestration", "roles", "investigator", "model"], "gpt-5")]
        )
    assert err.value.code == "conflicting-role-alias"


def test_deferred_extra_args_conflict_and_escape_hatch_removal(tmp_path: Path) -> None:
    base = {
        "orchestration": {
            "roles": {
                "worker": {
                    "harness": "claude",
                    "extraArgs": {"permission-mode": "plan", "verbose": None},
                }
            }
        }
    }
    # Switching off claude without removing extraArgs reports structured deferred conflict.
    switched = apply_settings_operations(
        base, [_op("set", ["orchestration", "roles", "worker", "harness"], "codex")]
    )
    conflicts = detect_deferred_extra_args_conflicts(switched.document)
    assert len(conflicts) == 1
    assert conflicts[0].code == "deferred-extra-args-incompatible"
    assert conflicts[0].path == "orchestration.roles.worker.extraArgs"
    assert conflicts[0].target_harness == "codex"
    assert conflicts[0].flag_names == ("permission-mode", "verbose")

    validation = validate_candidate_document(base, switched.document, tmp_path / "settings.json")
    assert len(validation.deferred_extra_args_conflicts) == 1
    assert any(err.code == "deferred-extra-args-incompatible" for err in validation.field_errors)

    # Escape hatch succeeds when switching off claude in the same request.
    cleared = apply_settings_operations(
        base,
        [
            _op("set", ["orchestration", "roles", "worker", "harness"], "codex"),
            _op("remove", ["orchestration", "roles", "worker", "extraArgs"]),
        ],
    )
    assert cleared.removed_extra_args_paths == ("orchestration.roles.worker.extraArgs",)
    assert "extraArgs" not in cleared.document["orchestration"]["roles"]["worker"]
    cleared_val = validate_candidate_document(base, cleared.document, tmp_path / "settings.json")
    assert cleared_val.field_errors == ()
    assert cleared_val.deferred_extra_args_conflicts == ()

    # Removing extraArgs while still targeting claude is refused; setting extraArgs is always refused.
    with pytest.raises(PatchRefusalError) as still_claude:
        apply_settings_operations(
            base, [_op("remove", ["orchestration", "roles", "worker", "extraArgs"])]
        )
    assert still_claude.value.code == "extra-args-remove-requires-off-claude"

    with pytest.raises(PatchRefusalError) as set_extra:
        apply_settings_operations(
            base, [_op("set", ["orchestration", "roles", "worker", "extraArgs"], {"a": None})]
        )
    assert set_extra.value.code == "extra-args-edit-refused"


def test_curator_profile_delete_rename_referential_integrity_guard(tmp_path: Path) -> None:
    profile = {
        "kind": "openai_compatible",
        "baseUrl": "http://127.0.0.1:8080/v1",
        "model": "qwen-local",
        "maxContext": 65536,
        "maxTokens": 8192,
    }
    base = {
        "orchestration": {
            "curatorPipeline": {
                "defaultProfile": "local",
                "profiles": {"local": profile},
            },
            "roles": {
                "curator": {"harness": "curator-pipeline", "model": "local"},
            },
            "rolesPerLevel": {
                "leaf": {
                    "curator": {"model": "local"},
                }
            },
        }
    }
    # Deleting referenced profile fails across defaultProfile, roles.curator, and rolesPerLevel.
    dangling = apply_settings_operations(
        base, [_op("remove", ["orchestration", "curatorPipeline", "profiles", "local"])]
    )
    ref_issues = check_curator_profile_references(base, dangling.document)
    ref_paths = {issue.path for issue in ref_issues}
    assert ref_paths == {
        "orchestration.curatorPipeline.defaultProfile",
        "orchestration.roles.curator.model",
        "orchestration.rolesPerLevel.leaf.curator.model",
    }
    assert all(issue.code == "curator-profile-in-use" for issue in ref_issues)

    # Atomic rename + repoint in one request passes cleanly.
    renamed = apply_settings_operations(
        base,
        [
            _op("set", ["orchestration", "curatorPipeline", "profiles", "local-v2"], profile),
            _op("remove", ["orchestration", "curatorPipeline", "profiles", "local"]),
            _op("set", ["orchestration", "curatorPipeline", "defaultProfile"], "local-v2"),
            _op("set", ["orchestration", "roles", "curator", "model"], "local-v2"),
            _op("set", ["orchestration", "rolesPerLevel", "leaf", "curator", "model"], "local-v2"),
        ],
    )
    renamed_val = validate_candidate_document(base, renamed.document, tmp_path / "settings.json")
    assert renamed_val.field_errors == ()


def test_full_strict_merge_validator_and_launch_time_invariants(tmp_path: Path) -> None:
    user_source = tmp_path / "user-settings.json"
    repo_source = tmp_path / "repo" / "system" / "settings.json"

    # Full strict merge combines user candidate with repo-local layer in memory.
    merged = validate_agentic_settings_layers(
        {"orchestration": {"roles": {"worker": {"harness": "codex", "model": "gpt-5"}}}},
        user_source,
        repo_data={"orchestration": {"roles": {"worker": {"effort": "high"}}}},
        repo_source=repo_source,
        emit_alias_warnings=False,
    )
    knobs = merged.resolved_role_knobs("worker")
    assert knobs.harness == "codex"
    assert knobs.model == "gpt-5"
    assert knobs.effort == "high"

    # Empty instruction overwrite is refused; non-empty overwrite passes.
    assert has_empty_instruction_overwrite("<overwrite>\n  \t \n") is True
    assert has_empty_instruction_overwrite("<overwrite>\nKeep rules.") is False
    empty_notes_doc = {"orchestration": {"roles": {"worker": {"notes": "<overwrite>\n   "}}}}
    empty_res = validate_candidate_document({}, empty_notes_doc, user_source)
    assert any(err.code == "empty_instruction_overwrite" for err in empty_res.field_errors)

    # Single-key serviceTier sync cleans opposite key when only one is edited.
    tier_base = {
        "orchestration": {
            "roles": {
                "worker": {
                    "harness": "codex",
                    "serviceTier": "fast",
                    "featureValues": {"service_tier": "fast"},
                }
            }
        }
    }
    synced = apply_settings_operations(
        tier_base, [_op("set", ["orchestration", "roles", "worker", "serviceTier"], "flex")]
    )
    assert synced.document["orchestration"]["roles"]["worker"] == {
        "harness": "codex",
        "serviceTier": "flex",
    }

    # Explicitly editing both with conflicting values reports conflicting_service_tier.
    conflict_doc = apply_settings_operations(
        {"orchestration": {"roles": {"worker": {"harness": "codex"}}}},
        [
            _op("set", ["orchestration", "roles", "worker", "serviceTier"], "fast"),
            _op(
                "set",
                ["orchestration", "roles", "worker", "featureValues", "service_tier"],
                "flex",
            ),
        ],
    ).document
    conflict_res = validate_candidate_document({}, conflict_doc, user_source)
    assert any(err.code == "conflicting_service_tier" for err in conflict_res.field_errors)

    # Candidate curator-pipeline checks exact case-sensitive existence and prompt budget.
    tight_doc = {
        "orchestration": {
            "curatorPipeline": {
                "defaultProfile": "local",
                "profiles": {
                    "local": {
                        "kind": "openai_compatible",
                        "baseUrl": "http://127.0.0.1:8080/v1",
                        "model": "tiny",
                        "maxContext": 10000,
                        "maxTokens": 4000,
                    }
                },
            },
            "roles": {"curator": {"harness": "curator-pipeline", "model": "Local"}},
        }
    }
    tight_res = validate_candidate_document({}, tight_doc, user_source)
    codes = {err.code for err in tight_res.field_errors}
    assert "curator-profile-prompt-budget" in codes
    assert "curator-pipeline-profile-not-found" in codes

    # stepUp distinctness refuses identical stepUp and preserves notes-only distinction.
    identical_step = {
        "orchestration": {
            "roles": {
                "worker": {
                    "harness": "codex",
                    "model": "gpt-5",
                    "stepUp": {"harness": "codex", "model": "gpt-5"},
                }
            }
        }
    }
    assert validate_candidate_document({}, identical_step, user_source).field_errors
    notes_only_step = {
        "orchestration": {
            "roles": {
                "worker": {
                    "harness": "codex",
                    "model": "gpt-5",
                    "stepUp": {"notes": "Escalate carefully on retry."},
                }
            }
        }
    }
    repo_layer = RepoLayerInput(document=None, source=None)
    assert (
        validate_candidate_document(
            {}, notes_only_step, user_source, repo_layer=repo_layer
        ).field_errors
        == ()
    )


def test_curator_prompt_budget_constants_and_formula_are_single_owned() -> None:
    assert token_gate.PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS == PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS
    assert token_gate.MIN_PROMPT_BUDGET_TOKENS == MIN_PROMPT_BUDGET_TOKENS
    assert token_gate.compute_prompt_budget(
        65_536, 8_192, overhead_tokens=2_048
    ) == compute_curator_prompt_budget(65_536, 8_192, overhead_tokens=2_048)
    with pytest.raises(CurationBackendError) as gate_err:
        token_gate.compute_prompt_budget(10_000, 4_000)
    with pytest.raises(CurationBackendError) as kernel_err:
        compute_curator_prompt_budget(10_000, 4_000)
    assert str(gate_err.value) == str(kernel_err.value)


def test_extract_preserved_deferred_keys_lists_non_v1_orchestration_entries() -> None:
    doc = {
        "$comment": "preserved top-level",
        "languages": {"python": {"enabled": True}},
        "orchestration": {
            "gateDelegation": {"policy": "all-human"},
            "concurrency": {"maxParallelLeaves": 2},
            "loops": {
                "defaults": {
                    "maxRounds": 5,
                    "reviewerReuse": "delta-verify",
                    "complexity": {"fullLoopAt": "high"},
                },
                "perLevel": {"leaf": {"loop": "scored"}},
                "perMaster": {"demo": {"leaf": {"loop": "full"}}},
            },
        },
    }
    assert extract_preserved_deferred_keys(doc) == [
        "orchestration.concurrency",
        "orchestration.gateDelegation",
        "orchestration.loops.defaults.complexity",
        "orchestration.loops.defaults.reviewerReuse",
        "orchestration.loops.perLevel",
        "orchestration.loops.perMaster",
    ]
    assert extract_preserved_deferred_keys({}) == []
