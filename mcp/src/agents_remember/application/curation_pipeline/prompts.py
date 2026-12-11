"""Model-agnostic structured prompts for the six phases, built from the shipped skill texts.

The static system prompt is the four curator reference documents verbatim, so every phase
speaks the repository's own vocabulary and rules. Phase prompts carry the rule that matters at
that step: default to ``moved`` or ``not_affected`` without verbatim grounding quotes, never
invent a bare citation marker, and repair only the named refusal.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import agents_remember

from .config import PINNED_SKILL_FILES
from .prompt_requests import (
    Phase1CardPromptRequest,
    Phase2aUnexplainedPromptRequest,
    Phase2bHunkMapPromptRequest,
    Phase2bInvariantPromptRequest,
    Phase2bProofMapPromptRequest,
    Phase2bSameFilePromptRequest,
    Phase2bSynthesisPromptRequest,
    Phase2eResidualPromptRequest,
    Phase3DependentPromptRequest,
    Phase5CoherenceRepairRequest,
    Phase5PublishRepairRequest,
    RepairPromptRequest,
)

STATIC_SYSTEM_PREAMBLE = """You are a strict, evidence-grounded Agents Remember Curator operating inside a bounded multi-step curation harness.

Your job is to review one leaf's code change against its memory tree and emit structured JSON that the repository's own writer and validators accept.

Absolute rules:
1. Every claim you emit is grounded in the provided diff, record, or card. When a quote is required, copy it verbatim.
2. Never invent a fact, a file path, a test node id, or a citation number.
3. Prefer the smallest correct edit. Never rewrite unchanged prose.
4. Emit exactly one JSON object, with the schema the prompt requests and no trailing commentary.
5. A refusal is evidence. Read it, fix exactly what it names, and do not flip a disposition to silence it.
"""


def build_static_system_prompt(skill_docs: dict[str, str]) -> str:
    """Assemble the static system prompt from the shipped curator documents."""

    sections = [STATIC_SYSTEM_PREAMBLE]
    for name in PINNED_SKILL_FILES:
        text = skill_docs.get(name)
        if text:
            sections.append(f"\n\n=== {name} ===\n{text}")
    return "".join(sections)


def resolve_pinned_skill_root(override: Path | None = None) -> Path:
    """The package-owned curator skill root, or the caller's explicit override."""

    if override is not None:
        return override
    return (
        Path(agents_remember.__file__).parent / "package_data/runtime/skills/l-01-agent-lifecycles"
    )


def load_verbatim_skill_docs(skill_root: Path) -> dict[str, str]:
    """Read each declared curator document verbatim; a missing one is a startup refusal."""

    docs: dict[str, str] = {}
    for name in PINNED_SKILL_FILES:
        path = skill_root / name
        if not path.is_file():
            raise FileNotFoundError(f"the shipped curator document is missing: {path}")
        docs[name] = path.read_text(encoding="utf-8")
    return docs


def compute_template_sha256(extra_paths: list[Path] | None = None) -> str:
    """Hash the prompt module and the shipped skill documents into one template identity."""

    digest = hashlib.sha256()
    paths = [Path(__file__), *sorted(extra_paths or [])]
    for path in paths:
        digest.update(path.as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes() if path.is_file() else b"")
        digest.update(b"\0")
    return digest.hexdigest()


def compact_json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)


def render_diffs_with_shared_refs(
    diffs: dict[str, str], shared_files: frozenset[str]
) -> dict[str, str]:
    """Replace a diff already carried by the shared prefix with a stable reference."""

    return {
        path: (
            "(see === FILE DIFF in the shared leaf context above)" if path in shared_files else text
        )
        for path, text in diffs.items()
    }


def render_verified_tests_block(
    verified_tests: dict[str, list[str]], shared_has_verified_tests: bool = False
) -> str:
    if shared_has_verified_tests:
        return "(see === VERIFIED TIP-C TEST NODEIDS === in the shared leaf context above)"
    return compact_json(verified_tests)


def build_phase1_card_prompt(request: Phase1CardPromptRequest) -> str:
    """Build a bounded Phase 1 prompt for one onboarding card or overview."""

    if request.use_targeted_hunks:
        mode = (
            'Use `edit_mode: "targeted_hunks"` with `hunks: [{"find": "<exact unique substring>", '
            '"replace": "<replacement>"}]`. NEVER rewrite the full file.'
        )
    elif request.is_new_card:
        mode = 'Use `edit_mode: "full_markdown"` with `updated_markdown: "<complete markdown>"`.'
    else:
        mode = 'Use `edit_mode: "targeted_hunks"` (preferred) or `"full_markdown"`.'
    anchor_note = (
        "\nSTALE JUDGMENT REFERENCE ANCHORS TO RESOLVE (BLOCKING):\n"
        "For EVERY listed stale reference number [n], verify the claim against the diff/source and either:\n"
        "  (a) replace its existing `- <finding> [n]` line with a citation table row ending in `[n]`, "
        "with a blank line before and after the two-line header:\n"
        "      | Finding | Anchor | Source |\n"
        "      | --- | --- | --- |\n"
        "      | <accurate finding> [n] | `<symbol>` or n/a | <repo-path or repo-path:start-end> |\n"
        "  (b) withdraw the reference by deleting its evidence line and any prose citing `[n]`, "
        'and listing `"n"` in `withdrawn_refs`.\n'
        "Never keep two lines using the same `[n]`.\n"
        f"Judgment anchors: {compact_json(request.judgment_anchors)}\n"
        f"Current sidecar references: {compact_json(request.sidecar_references)}\n"
        if request.judgment_anchors
        else ""
    )
    retry_block = (
        f"\nPREVIOUS EDIT / CITATION_FIX ERROR TO FIX:\n{request.retry_error}\n"
        if request.retry_error
        else ""
    )
    chunk_block = (
        f"\nCHUNK MODE ({request.chunk_info}): review one bounded slice of a large card and emit hunks only "
        'inside this chunk, or `action: "no_change"`.\n'
        if request.chunk_info
        else ""
    )
    diffs = compact_json(
        render_diffs_with_shared_refs(request.source_diffs, request.shared_diff_files)
    )
    return (
        "PHASE 1 — ONBOARDING CARD REVIEW & UPDATE\n"
        f"Target card path (onboarding-relative): {request.card_rel_path}\n"
        f"Card exists: {not request.is_new_card}\n"
        f"Edit rule: {mode}\n"
        "CITATION RULE: keep unchanged bullet lists as `- ... [n]` bullets. Never invent a bare "
        "`- <claim> [N]` bullet for a new reference. Author a new citation, or replace a stale one, "
        "as a pipe table row inside a full two-line header and blank lines; omit `[N]` on brand-new "
        "rows so citation_fix mints the number.\n"
        "BREVITY: touch only lines affected by the diff and the listed stale anchors. Keep `summary` "
        "to one sentence and `reason` to one or two.\n"
        f"{chunk_block}{anchor_note}{retry_block}\n"
        f"--- RELEVANT SOURCE DIFFS (B..C) ---\n{diffs}\n\n"
        f"--- CURRENT CARD MARKDOWN ---\n{request.existing_markdown or '<NEW CARD — DOES NOT EXIST YET>'}\n\n"
        "Return ONLY one JSON object:\n"
        "{\n"
        '  "action": "update" | "create" | "no_change",\n'
        '  "behavior_changed": true | false,\n'
        '  "summary": "one technical sentence",\n'
        '  "reason": "concrete onboarding trace rationale",\n'
        '  "edit_mode": "targeted_hunks" | "full_markdown" | "none",\n'
        '  "hunks": [{"find": "...", "replace": "..."}],\n'
        '  "updated_markdown": null,\n'
        '  "withdrawn_refs": []\n'
        "}\n"
    )


def build_phase2a_unexplained_prompt(request: Phase2aUnexplainedPromptRequest) -> str:
    """Build a bounded Phase 2a prompt for unexplained items on one file."""

    return (
        "PHASE 2a — UNEXPLAINED CHANGE JUDGMENT\n"
        f"Source path: {request.path}\n"
        f"Task document ref: {request.task_doc_ref}\n"
        'For each item with `coverageState == "covered"`, choose ONE:\n'
        "  - `no_invariant`: purely local implementation/refactor/doc/test detail with no cross-cutting "
        "invariant (required for delete-only hunks).\n"
        "  - `attach`: attach a `target` realization to an existing live invariant via `entries[]` "
        "with `invariant_id`.\n"
        "  - `author`: author a genuinely new cross-cutting invariant, with admission criteria, a "
        "title of at most 80 characters, semantic scope, and proofs from verified tests.\n"
        "Uncovered items are answered by the file's onboarding trace row; emit no `hunk:` row for them.\n\n"
        f"--- UNEXPLAINED ITEMS ---\n{compact_json(request.items)}\n\n"
        f"--- EXISTING LIVE INVARIANTS ON THIS FILE / LEAF ---\n{compact_json(request.candidate_invariants)}\n\n"
        f"--- VERIFIED TIP-C TEST NODEIDS ---\n{render_verified_tests_block(request.verified_tests, request.shared_has_verified_tests)}\n\n"
        "Return ONLY one JSON object:\n"
        "{\n"
        '  "reasoning": "concise technical analysis",\n'
        '  "judgments": [{"row_subject": "hunk:sha256:... or file:path@blob", '
        '"decision": "no_invariant" | "attach" | "author", "reason": "..."}],\n'
        '  "entries": [],\n'
        '  "records": []\n'
        "}\n"
    )


def build_phase2b_same_file_prompt(request: Phase2bSameFilePromptRequest) -> str:
    """Build a bounded same-file live-invariant screening prompt."""

    header = f" ({request.chunk_info})" if request.chunk_info else ""
    expected = [
        str(candidate.get("id") or "")
        for candidate in request.candidate_invariants
        if candidate.get("id")
    ]
    diff_block = (
        "(see verbatim file diff in the shared leaf context above)"
        if request.file_diff_in_shared
        else request.file_diff
    )
    return (
        f"PHASE 2b-bis — SAME-FILE LIVE-INVARIANT SCREENING{header}\n"
        f"Changed source file: {request.path}\n"
        f"Task document ref: {request.task_doc_ref}\n"
        "These live invariants are already realized in this changed file but were not hit by an "
        "anchor-span diff. Screen every candidate against the file diff.\n\n"
        "STRICT FALSE-POSITIVE CONTROL (DEFAULT = `not_affected`):\n"
        f"- Emit exactly one decision for every invariant id in: {json.dumps(expected)}\n"
        "- If the diff does not alter the contract, conditions or exclusions, and adds no new "
        "realization, choose `not_affected` and emit nothing else for that invariant.\n"
        "- `changed` requires BOTH a verbatim `invariant_quote` from the record and a verbatim "
        "`diff_quote` from the diff, an updated record with `keep`, and a `changed` history row.\n"
        "- `extended` requires both quotes, a new realization entry, and an `extended` history row "
        "with a handoff cover.\n"
        "- Without both quotes you MUST choose `not_affected`.\n\n"
        f"--- LIVE INVARIANTS REALIZED IN {request.path} ---\n{compact_json(request.candidate_invariants)}\n\n"
        f"--- FILE DIFF ({request.path}) ---\n{diff_block}\n\n"
        f"--- VERIFIED TIP-C TEST NODEIDS ---\n{render_verified_tests_block(request.verified_tests, request.shared_has_verified_tests)}\n\n"
        "Return ONLY one JSON object:\n"
        "{\n"
        '  "reasoning": "concise file-level screening summary",\n'
        '  "decisions": [{"invariant_id": "INV-...", '
        '"verdict": "not_affected" | "extended" | "changed", "reason": "...", '
        '"invariant_quote": "...", "diff_quote": "..."}],\n'
        '  "entries": [],\n'
        '  "records": [],\n'
        '  "history_rows": []\n'
        "}\n"
    )


def _invariant_prompt_header(request: Phase2bInvariantPromptRequest) -> str:
    invariant_id = str(request.item.get("invariantId") or "")
    escalation = (
        f"\nFRESH RE-EVALUATION TRIGGERED BY: {request.escalation_trigger}\n"
        "Re-judge independently from the original inputs below.\n"
        if request.escalation_trigger
        else ""
    )
    covers = request.required_cover_entry_ids
    cover_rule = (
        f"\nANCHOR-COVERAGE RULE: this item has {len(covers)} touched/stale entry anchor(s) that "
        f"must be covered: {json.dumps(covers)}.\n"
        "- `no_impact` carries no covers and leaves the item open. When meaning is unchanged but the "
        "anchor moved, emit `moved` with covers listing every id above.\n"
        if covers
        else ""
    )
    return (
        "PHASE 2b — INVARIANT JUDGMENT\n"
        f"Worklist kind: {request.item.get('worklistItemKind')}\n"
        f"Invariant ID: {invariant_id}\n"
        f"Task document ref: {request.task_doc_ref}\n"
        f"{escalation}{cover_rule}\n"
        "DECISION RULES (DEFAULT = `moved` when anchors shifted, `no_impact` when zero anchors):\n"
        "- `moved`: line numbers, helper names, comments, tests or surrounding code changed without "
        "altering the invariant's behavior, constraint, default, error condition, threshold, refusal "
        "or contractual promise. Leave both quotes empty and cover every touched/stale anchor.\n"
        "- `changed`: the diff genuinely alters the runtime behavior, constraint, default, error "
        "condition, threshold, refusal or contractual promise. Supply both verbatim quotes, update "
        "the record with `keep` for unchanged fields, and emit a changed row with a valid `effect`.\n"
        "- `extended`: meaning is unchanged and the diff adds a concrete realization or proof. Supply "
        "both quotes, add the entry, and emit an extended row with a handoff cover.\n"
        "- If you cannot supply BOTH quotes, choose `moved` (or `no_impact` with zero anchors).\n"
        "- `deleted`: remove entries or retire the invariant.\n"
        "- Never use `keep` on a retired record or name an unkeepable field.\n\n"
        f"--- INVARIANT RECORD (CATALOG) ---\n{compact_json(request.invariant_record)}\n\n"
    )


def build_phase2b_invariant_prompt(request: Phase2bInvariantPromptRequest) -> str:
    """Build a bounded Phase 2b judgment prompt for one touched or stale invariant."""

    diffs = compact_json(
        render_diffs_with_shared_refs(request.full_file_diffs, request.shared_diff_files)
    )
    tests = render_verified_tests_block(request.verified_tests, request.shared_has_verified_tests)
    return _invariant_prompt_header(request) + (
        f"--- WORKLIST ITEM (ANCHORS & HUNKS) ---\n{compact_json(request.item)}\n\n"
        f"--- SIDECAR ENTRIES FOR THIS INVARIANT ---\n{compact_json(request.realization_entries)}\n\n"
        f"--- ADDITIONAL TOUCHED FILE DIFFS ---\n{diffs}\n\n"
        f"--- VERIFIED TIP-C TEST NODEIDS ---\n{tests}\n\n"
        "Return ONLY one JSON object:\n"
        "{\n"
        '  "reasoning": "step-by-step analysis",\n'
        '  "disposition": "changed" | "extended" | "moved" | "deleted" | "no_impact",\n'
        '  "invariant_quote": "verbatim clause altered or extended (empty if moved/no_impact)",\n'
        '  "diff_quote": "verbatim changed line(s) (empty if moved/no_impact)",\n'
        '  "entries": [],\n'
        '  "records": [],\n'
        f'  "history_row": {{"subject": "{request.item.get("invariantId")}", "disposition": "...", "reason": "..."}}\n'
        "}\n"
    )


def build_phase2b_hunk_map_prompt(request: Phase2bHunkMapPromptRequest) -> str:
    """Build a bounded map prompt summarizing non-anchor hunks for one invariant."""

    expected = collect_hunk_ids(request.hunks)
    tests = render_verified_tests_block(request.verified_tests, request.shared_has_verified_tests)
    return (
        f"PHASE 2b — INVARIANT HUNK MAP CHUNK ({request.chunk_index + 1}/{request.total_chunks})\n"
        f"Invariant ID: {request.invariant_id}\n"
        "Inspect every hunk against the invariant's statement, conditions and exclusions.\n"
        f"- Emit exactly one summary for every hunk_id in: {json.dumps(expected)}.\n"
        "- Copy `hunk_id` verbatim and keep every entry id, symbol and test node id exact.\n"
        '- Set `behaviour_change` to "yes", "no" or "unclear"; keep `quote` to at most three verbatim lines.\n\n'
        f"--- INVARIANT RECORD ---\n{compact_json(request.invariant_record)}\n\n"
        f"--- ANCHOR METADATA ---\n{compact_json(request.anchors_meta)}\n\n"
        f"--- VERIFIED TIP-C TEST NODEIDS ---\n{tests}\n\n"
        f"--- HUNKS IN THIS CHUNK ({len(request.hunks)}) ---\n{compact_json(request.hunks)}\n\n"
        "Return ONLY one JSON object:\n"
        '{"hunk_summaries": [{"hunk_id": "...", "touches_condition": [], "touches_exclusion": [], '
        '"behaviour_change": "yes"|"no"|"unclear", "quote": "...", "entry_ids": [], "test_nodeids": []}]}\n'
    )


def build_phase2b_proof_hunk_map_prompt(request: Phase2bProofMapPromptRequest) -> str:
    """Build a bounded map prompt for proof-anchor (test-file) hunks."""

    expected = collect_hunk_ids(request.proof_hunks_with_critical)
    tests = render_verified_tests_block(request.verified_tests, request.shared_has_verified_tests)
    return (
        f"PHASE 2b — PROOF-ANCHOR HUNK MAP CHUNK ({request.chunk_index + 1}/{request.total_chunks})\n"
        f"Invariant ID: {request.invariant_id}\n"
        "Inspect every proof-anchor hunk against this invariant.\n"
        f"- Emit exactly one summary for every hunk_id in: {json.dumps(expected)}.\n"
        "- Copy every critical assertion/expect/raises/test-name line verbatim. If any expected value, "
        'threshold, message or assertion outcome changed, set `behaviour_change` to "unclear".\n\n'
        f"--- INVARIANT RECORD ---\n{compact_json(request.invariant_record)}\n\n"
        f"--- ANCHOR METADATA ---\n{compact_json(request.anchors_meta)}\n\n"
        f"--- VERIFIED TIP-C TEST NODEIDS ---\n{tests}\n\n"
        f"--- PROOF HUNKS + CRITICAL LINES ({len(request.proof_hunks_with_critical)}) ---\n"
        f"{compact_json(request.proof_hunks_with_critical)}\n\n"
        "Return ONLY one JSON object:\n"
        '{"hunk_summaries": [{"hunk_id": "...", "touches_condition": [], "touches_exclusion": [], '
        '"behaviour_change": "yes"|"no"|"unclear", "quote": "...", "critical_lines": [], '
        '"entry_ids": [], "test_nodeids": []}]}\n'
    )


def build_phase2b_sidecar_map_prompt(
    *,
    invariant_id: str,
    chunk_index: int,
    total_chunks: int,
    invariant_record: dict[str, Any],
    sidecar_entries: list[dict[str, Any]],
) -> str:
    """Build a bounded map prompt compacting an oversized sidecar entry list."""

    expected = [str(entry.get("id") or "") for entry in sidecar_entries]
    return (
        f"PHASE 2b — SIDECAR ENTRY MAP CHUNK ({chunk_index + 1}/{total_chunks})\n"
        f"Invariant ID: {invariant_id}\n"
        "Extract compact structured facts for every sidecar entry without losing spellings.\n"
        f"- Emit exactly one object for every entry id in: {json.dumps(expected)}.\n\n"
        f"--- INVARIANT RECORD ---\n{compact_json(invariant_record)}\n\n"
        f"--- SIDECAR ENTRIES IN THIS CHUNK ({len(sidecar_entries)}) ---\n{compact_json(sidecar_entries)}\n\n"
        "Return ONLY one JSON object:\n"
        '{"sidecar_summaries": [{"entry_id": "...", "section": "realizes"|"proves", "path": "...", '
        '"locator": {}, "role_summary": "...", "test_nodeids": []}]}\n'
    )


def build_phase2b_synthesis_prompt(request: Phase2bSynthesisPromptRequest) -> str:
    """Build a bounded synthesis prompt combining verbatim hunks and mapped summaries."""

    escalation = (
        f"\nFRESH RE-EVALUATION TRIGGERED BY: {request.escalation_trigger}\n"
        if request.escalation_trigger
        else ""
    )
    covers = (
        f"\nANCHOR-COVERAGE RULE: cover every id in {json.dumps(request.required_cover_entry_ids)}; "
        "`no_impact` carries no covers and leaves the item open.\n"
        if request.required_cover_entry_ids
        else ""
    )
    tests = render_verified_tests_block(request.verified_tests, request.shared_has_verified_tests)
    return (
        "PHASE 2b — INVARIANT JUDGMENT (MAP-REDUCE SYNTHESIS)\n"
        f"Worklist kind: {request.item_meta.get('worklistItemKind')}\n"
        f"Invariant ID: {request.item_meta.get('invariantId')}\n"
        f"Task document ref: {request.task_doc_ref}\n"
        f"{escalation}{covers}"
        "\nDEFAULT = `moved` when anchors shifted, `no_impact` when zero anchors. `changed` and "
        "`extended` require both verbatim quotes, as in the single-call judgment. Cite the hunk ids "
        "you relied on.\n\n"
        f"--- INVARIANT RECORD ---\n{compact_json(request.invariant_record)}\n\n"
        f"--- WORKLIST ANCHORS ---\n{compact_json(request.item_meta)}\n\n"
        f"--- VERBATIM ANCHOR-RELEVANT & UNCLEAR HUNKS ({len(request.verbatim_hunks)}) ---\n"
        f"{compact_json(request.verbatim_hunks)}\n\n"
        f"--- MAPPED NON-ANCHOR HUNK SUMMARIES ({len(request.mapped_hunk_summaries)}) ---\n"
        f"{compact_json(request.mapped_hunk_summaries)}\n\n"
        f"--- SIDECAR ENTRIES / SUMMARIES ---\n{compact_json(request.realization_entries)}\n\n"
        f"--- VERIFIED TIP-C TEST NODEIDS ---\n{tests}\n\n"
        "Return ONLY one JSON object:\n"
        "{\n"
        '  "reasoning": "step-by-step analysis citing hunk ids",\n'
        '  "disposition": "changed" | "extended" | "moved" | "deleted" | "no_impact",\n'
        '  "invariant_quote": "...",\n'
        '  "diff_quote": "...",\n'
        '  "entries": [],\n'
        '  "records": [],\n'
        f'  "history_row": {{"subject": "{request.item_meta.get("invariantId")}", "disposition": "...", "reason": "..."}}\n'
        "}\n"
    )


def build_phase2c_family_prompt(
    *,
    family_id: str,
    family_record: dict[str, Any],
    member_outcomes: list[dict[str, Any]],
    route_condition_items: list[dict[str, Any]],
    new_invariants_from_2a: list[dict[str, Any]],
) -> str:
    """Build a bounded Phase 2c prompt for a reached family and its route condition."""

    route_note = (
        "\nCRITICAL: this family has an active route-condition item. `no_impact` is forbidden; "
        "update routes and use `rerouted`, `assigned`, `changed` or `retired`.\n"
        if route_condition_items
        else ""
    )
    return (
        "PHASE 2c — FAMILY & ROUTE JUDGMENT\n"
        f"Family ID: {family_id}\n{route_note}\n"
        "RULES:\n"
        "- Emit one history row with `subject` the family id and `examined` every member id.\n"
        "- Guarantee changed: update the family record and use `changed` with a valid `effect`.\n"
        "- Only routes changed: update `routes` and use `rerouted` or `assigned`, with no `effect`.\n"
        "- Neither changed and no route condition: `no_impact` with no `effect`.\n\n"
        f"--- FAMILY RECORD ---\n{compact_json(family_record)}\n\n"
        f"--- MEMBER OUTCOMES FROM PHASE 2b ---\n{compact_json(member_outcomes)}\n\n"
        f"--- ROUTE CONDITION ITEMS ---\n{compact_json(route_condition_items)}\n\n"
        f"--- NEWLY AUTHORED INVARIANTS FROM PHASE 2a ---\n{compact_json(new_invariants_from_2a)}\n\n"
        "Return ONLY one JSON object:\n"
        "{\n"
        '  "reasoning": "...",\n'
        '  "records": [],\n'
        f'  "history_row": {{"subject": "{family_id}", '
        '"disposition": "changed"|"rerouted"|"assigned"|"retired"|"no_impact", '
        '"examined": [], "reason": "..."}\n'
        "}\n"
    )


def build_phase2c_membership_prompt(
    *,
    invariant_id: str,
    invariant_summary: dict[str, Any],
    existing_families: list[dict[str, Any]],
) -> str:
    """Build a bounded prompt for an unassigned invariant's membership."""

    return (
        "PHASE 2c — UNASSIGNED INVARIANT MEMBERSHIP JUDGMENT\n"
        f"Invariant ID: {invariant_id}\n"
        "Decide whether this invariant belongs to an existing family or has no family.\n"
        "- If no family applies, emit a history row with subject `membership:<invariant>` and "
        "disposition `no_family`, listing the families considered.\n"
        "- If it belongs to an existing family, update that family and emit its history row.\n\n"
        f"--- INVARIANT ---\n{compact_json(invariant_summary)}\n\n"
        f"--- EXISTING FAMILIES ---\n{compact_json(existing_families)}\n\n"
        "Return ONLY one JSON object:\n"
        "{\n"
        '  "reasoning": "...",\n'
        '  "records": [],\n'
        f'  "history_row": {{"subject": "membership:{invariant_id}", "disposition": "no_family", '
        '"considered": [], "reason": "..."}\n'
        "}\n"
    )


def build_phase2e_residual_closure_prompt(request: Phase2eResidualPromptRequest) -> str:
    """Build a bounded prompt closing remaining unexplained hunks and membership rows."""

    tests = render_verified_tests_block(request.verified_tests, request.shared_has_verified_tests)
    return (
        "PHASE 2e — PRE-COMMIT RESIDUAL CLOSURE\n"
        f"Task document ref: {request.task_doc_ref}\n"
        "Review every remaining uncovered unexplained hunk and every unassigned newly authored "
        "invariant before the write.\n"
        "- For each hunk, emit a `no_invariant` history row or a concrete realization entry.\n"
        "- For each new invariant, assign it to a compatible family or emit a `no_family` row using "
        "the `handoff:<entry id>` subject form.\n"
        "- Only assign a new clause to a family when every realization path lies inside that "
        "family's routes and the guarantee matches.\n\n"
        f"--- UNCOVERED UNEXPLAINED HUNKS ({len(request.uncovered_hunks)}) ---\n"
        f"{compact_json(request.uncovered_hunks)}\n\n"
        f"--- UNASSIGNED NEW INVARIANTS ({len(request.unassigned_new_invariants)}) ---\n"
        f"{compact_json(request.unassigned_new_invariants)}\n\n"
        f"--- EXISTING FAMILIES ---\n{compact_json(request.existing_families)}\n\n"
        f"--- PHASE 2b INVARIANT OUTCOMES ---\n{compact_json(request.phase2b_outcomes)}\n\n"
        f"--- ALREADY AUTHORED ENTRIES ---\n{compact_json(request.authored_entries_summary)}\n\n"
        f"--- VERIFIED TIP-C TEST NODEIDS ---\n{tests}\n\n"
        "Return ONLY one JSON object:\n"
        '{"reasoning": "...", "entries": [], "records": [], "history": []}\n'
    )


def build_phase2d_generic_prompt(
    *,
    item: dict[str, Any],
    record_json: dict[str, Any] | None,
    relevant_diffs: dict[str, str],
    allow_developer_raise: bool,
    shared_diff_files: frozenset[str] = frozenset(),
) -> str:
    """Build a bounded prompt for a generic worklist item."""

    kind = str(item.get("kind") or "")
    raise_rule = (
        "You may emit `raise` if the reconsideration condition is genuinely met."
        if allow_developer_raise
        else "`raise` is forbidden here; use `still_rejected` with `repoint` when an anchor moved."
    )
    diffs = compact_json(render_diffs_with_shared_refs(relevant_diffs, shared_diff_files))
    return (
        f"PHASE 2d — WORKLIST ITEM JUDGMENT ({kind})\n"
        f"Subject: {item.get('subject')}\n"
        f"{raise_rule if kind == 'reconsideration_candidate' else ''}\n"
        "Follow the repository's own rules for this worklist kind. Every mutated base record must "
        "carry a matching history row.\n\n"
        f"--- WORKLIST ITEM ---\n{compact_json(item)}\n\n"
        f"--- STORED RECORD JSON ---\n{compact_json(record_json)}\n\n"
        f"--- RELEVANT DIFFS ---\n{diffs}\n\n"
        "Return ONLY one JSON object:\n"
        '{"reasoning": "...", "records": [], "history_rows": []}\n'
    )


def build_phase3_dependent_prompt(request: Phase3DependentPromptRequest) -> str:
    """Build a bounded Phase 3 prompt for one changed document or dependent."""

    deferral_rule = ""
    if request.blocking_deferrals and request.document_edited_in_leaf:
        deferral_rule = (
            f"\nBLOCKING DUE DEFERRALS: {compact_json(request.blocking_deferrals)}\n"
            "Because the document was edited in this leaf, resolve or redefer each due deferral in "
            "the same confirmation record.\n"
        )
    elif request.dependent_meta.get("deferred") and not request.document_edited_in_leaf:
        deferral_rule = (
            "\nDEFERRAL GUARD: this dependent has open deferrals and its watched document was not "
            "edited. Confirm is refused; choose `skip_deferred_unedited` or a deferral-only write.\n"
        )
    chunk_note = f"\nCHUNK NOTE: {request.chunk_info}\n" if request.chunk_info else ""
    in_shared = (
        request.document_edited_in_leaf
        and request.document_path in request.shared_diff_files
        and not request.chunk_info
    )
    doc_block = (
        "(see verbatim file diff in the shared leaf context above)"
        if in_shared
        else request.document_diff_or_excerpt
    )
    link_diffs = compact_json(
        render_diffs_with_shared_refs(request.touched_link_diffs, request.shared_diff_files)
    )
    return (
        "PHASE 3 — DEPENDENT CONFIRMATION & DEFERRAL JUDGMENT\n"
        f"Leaf ID: {request.leaf_id}\n"
        f"Dependent ID: {request.dependent_id}\n"
        f"Watched document: {request.document_path} (edited_in_leaf={request.document_edited_in_leaf})\n"
        f"{deferral_rule}{chunk_note}\n"
        "RULES:\n"
        "- Use `fields.stands_on_patch` with `keep_unchanged: true`, and remove or update every "
        "unresolvable link.\n"
        "- Include `fields.confirmed` with `fields.confirmed.task` set to this leaf's id, "
        "`role`='curator', and a concrete `statement`.\n"
        "- Pair every confirmation with a changed history row for the dependent.\n"
        "- Never copy writer-owned `blob`, `content` or `revision` fields.\n\n"
        f"--- DEPENDENT METADATA ---\n{compact_json(request.dependent_meta)}\n\n"
        f"--- CURRENT STANDS_ON TARGETS ---\n{compact_json(request.stands_on_targets_chunk)}\n\n"
        f"--- UNRESOLVABLE LINKS (MUST REMOVE OR UPDATE) ---\n{compact_json(request.unresolvable_links)}\n\n"
        f"--- DOCUMENT DIFF / CONTENT ---\n{doc_block}\n\n"
        f"--- TOUCHED STANDS_ON DIFFS ---\n{link_diffs}\n\n"
        "Return ONLY one JSON object:\n"
        "{\n"
        '  "reasoning": "...",\n'
        '  "action": "confirm" | "deferral_only" | "skip_deferred_unedited",\n'
        f'  "record": {{"key": "dep-{request.dependent_id.lower()}", "kind": "dependent", '
        f'"id": "{request.dependent_id}", "fields": {{}}}},\n'
        f'  "history_row": {{"subject": "{request.dependent_id}", "disposition": "changed", '
        '"effect": "clarify", "reason": "..."}\n'
        "}\n"
    )


def build_phase4_conflict_reconcile_prompt(
    *, conflict: dict[str, Any], original_inputs: dict[str, Any]
) -> str:
    """Build one bounded reconciliation prompt for a detected cross-phase conflict."""

    return (
        "PHASE 4 — CROSS-PHASE CONSISTENCY RECONCILIATION\n"
        "A deterministic pre-assembly check found a conflict between a card judgment and an "
        "invariant disposition. Inspect the original inputs and decide whether the Phase 2 "
        "disposition was accurate.\n\n"
        f"--- DETECTED CONFLICT ---\n{compact_json(conflict)}\n\n"
        f"--- ORIGINAL DIFF & RECORD INPUTS ---\n{compact_json(original_inputs)}\n\n"
        "Return ONLY one JSON object:\n"
        '{"reasoning": "...", "resolution": "keep_phase2" | "update_phase2", '
        '"entries": [], "records": [], "history_rows": []}\n'
    )


def build_phase4_missing_record_guard_prompt(
    *,
    subject: str,
    history_row: dict[str, Any],
    original_inputs: dict[str, Any],
    added_entries: list[dict[str, Any]] | None = None,
) -> str:
    """Build a targeted pre-write guard prompt for a changed row without a revision record."""

    entries = list(added_entries or ())
    if entries:
        options = (
            "Choose ONE:\n"
            "  (1) `keep_extended`: meaning did not change and a new realization was added; keep the "
            "entries, leave records empty, and emit an `extended` row with the handoff cover.\n"
            "  (2) `author_revision`: meaning changed; emit the updated invariant record with `keep` "
            "and a `changed` row with a valid effect.\n"
            "  (3) `reclassify_disposition`: meaning did not change and the added entries are "
            "unnecessary; emit `moved` or `no_impact` with the preserved covers and no effect.\n\n"
            f"--- EXISTING ADDED ENTRIES FOR {subject} ---\n{compact_json(entries)}\n\n"
        )
        choice = '"keep_extended" | "author_revision" | "reclassify_disposition"'
        dispositions = '"extended" | "changed" | "moved" | "no_impact"'
    else:
        options = (
            "Choose ONE:\n"
            "  (a) `author_revision`: meaning changed; emit the updated record with `keep` and a "
            "`changed` row with a valid effect.\n"
            "  (b) `reclassify_disposition`: meaning did not change; emit `moved` or `no_impact` "
            "with the preserved covers and no effect.\n\n"
        )
        choice = '"author_revision" | "reclassify_disposition"'
        dispositions = '"changed" | "moved" | "no_impact"'
    return (
        f"PHASE 4 PRE-WRITE GUARD — MISSING INVARIANT REVISION RECORD ({subject})\n"
        f"The history row for `{subject}` has disposition {history_row.get('disposition')!r}, which "
        "requires a matching updated invariant object in `records[]`, but none exists.\n\n"
        + options
        + f"--- CURRENT HISTORY ROW ---\n{compact_json(history_row)}\n\n"
        + f"--- ORIGINAL INVARIANT RECORD & WORKLIST ITEM ---\n{compact_json(original_inputs)}\n\n"
        + "Return ONLY one JSON object:\n"
        + "{\n"
        + f'  "reasoning": "why you chose {choice}",\n'
        + f'  "choice": {choice},\n'
        + '  "records": [],\n'
        + f'  "history_row": {{"subject": "{subject}", "disposition": {dispositions}, '
        '"covers": [], "reason": "..."}\n' + "}\n"
    )


def build_repair_prompt(request: RepairPromptRequest) -> str:
    """Build a bounded repair prompt for a writer or quality refusal."""

    return (
        f"{request.phase_name} — TARGETED REPAIR ROUND {request.round_num}\n"
        "ANTI-GAMING RULE: never flip a disposition to silence a refusal. Fix structural, field, "
        "cover, proof, keep, stands_on_patch, because, examined or missing-row issues directly. If a "
        "disposition genuinely must be reconsidered, list its subject in "
        "`request_fresh_rejudgment_subjects` instead of changing it here.\n\n"
        f"--- EXACT REFUSAL PROBLEMS / OPEN ITEMS ---\n{compact_json(request.problems)}\n\n"
        f"--- AFFECTED HANDOFF ITEMS ---\n"
        f"entries: {compact_json(request.affected_entries)}\n"
        f"records: {compact_json(request.affected_records)}\n"
        f"history: {compact_json(request.affected_history)}\n\n"
        f"--- RELEVANT CONTEXT ---\n{compact_json(request.context_snippets)}\n\n"
        "Return ONLY one JSON object:\n"
        "{\n"
        '  "reasoning": "root cause and fix",\n'
        '  "upsert_entries": [], "remove_entry_ids": [],\n'
        '  "upsert_records": [], "remove_record_keys": [],\n'
        '  "upsert_history": [], "remove_history_subjects": [],\n'
        '  "request_fresh_rejudgment_subjects": [{"subject": "INV-...", "trigger": "..."}]\n'
        "}\n"
    )


def build_phase5_coherence_prompt(
    *,
    batch_index: int,
    total_batches: int,
    candidates: list[dict[str, Any]],
    changed_memory_files: list[str],
    phase_summaries: dict[str, Any],
) -> str:
    """Build a bounded prompt judging prepared curator-coherence candidates."""

    return (
        f"PHASE 5 — CURATOR COHERENCE JUDGMENTS (Batch {batch_index}/{total_batches})\n"
        "Emit exactly one judgment for every candidate. Copy `sourceFile`, `onboardingFile` and "
        "`classification` verbatim.\n"
        "VALID DISPOSITIONS: reconciled, preserved, extended, superseded, no-content-impact, "
        "no-route-impact, contradicted, capture-candidate.\n"
        "Every `evidenceRef` names one existing regular file with a `code:`, `memory:onboarding/` "
        "or `task:` prefix; for a route overview whose source is a directory use the memory file.\n\n"
        f"--- PREPARED CANDIDATES (MUST COVER 100%) ---\n{compact_json(candidates)}\n\n"
        f"--- MEMORY FILES CHANGED IN THIS LEAF ---\n{compact_json(changed_memory_files)}\n\n"
        f"--- PHASE 1-3 CURATION SUMMARIES ---\n{compact_json(phase_summaries)}\n\n"
        "Return ONLY one JSON object:\n"
        '{"reasoning": "...", "judgments": [{"sourceFile": "...", "onboardingFile": "...", '
        '"classification": "...", "disposition": "...", "rationale": "...", "evidenceRef": "..."}]}\n'
    )


def build_phase5_coherence_repair_prompt(request: Phase5CoherenceRepairRequest) -> str:
    """Build a missing-only coherence repair prompt after a coverage mismatch."""

    return (
        f"PHASE 5 — CURATOR COHERENCE MISSING-CANDIDATE REPAIR "
        f"(Batch {request.batch_index}/{request.total_batches})\n"
        "Emit only one judgment for each missing prepared candidate below, with tuple fields copied "
        "character for character. Emit no duplicate tuples and no candidates outside the missing list.\n\n"
        f"--- MALFORMED / EXTRA TUPLES (REJECTED) ---\n{compact_json(request.malformed_tuples)}\n\n"
        f"--- DUPLICATE TUPLES (REJECTED) ---\n{compact_json(request.duplicate_tuples)}\n\n"
        f"--- MISSING PREPARED CANDIDATES ---\n{compact_json(request.missing_candidates)}\n\n"
        f"--- MEMORY FILES CHANGED IN THIS LEAF ---\n{compact_json(request.changed_memory_files)}\n\n"
        f"--- PHASE 1-3 CURATION SUMMARIES ---\n{compact_json(request.phase_summaries)}\n\n"
        "Return ONLY one JSON object:\n"
        '{"reasoning": "...", "judgments": [{"sourceFile": "...", "onboardingFile": "...", '
        '"classification": "...", "disposition": "...", "rationale": "...", "evidenceRef": "..."}]}\n'
    )


def build_phase5_coherence_publish_repair_prompt(request: Phase5PublishRepairRequest) -> str:
    """Build a repair prompt for publish-refused coherence evidence references."""

    return (
        "PHASE 5 — CURATOR COHERENCE PUBLISH-REFUSAL REPAIR\n"
        "Publish refused judgments whose `evidenceRef` named no existing regular file. Re-emit only "
        "the offending judgments with valid regular-file references.\n\n"
        f"--- EXACT REFUSAL ---\nsummary: {request.refusal_summary}\ndetail: {request.refusal_detail}\n\n"
        f"--- OFFENDING JUDGMENTS (REJECTED) ---\n{compact_json(request.offending_judgments)}\n\n"
        f"--- OFFENDING CANDIDATES (RE-EMIT 100% VERBATIM) ---\n{compact_json(request.offending_candidates)}\n\n"
        f"--- MEMORY FILES CHANGED IN THIS LEAF ---\n{compact_json(request.changed_memory_files)}\n\n"
        f"--- PHASE 1-3 CURATION SUMMARIES ---\n{compact_json(request.phase_summaries)}\n\n"
        "Return ONLY one JSON object:\n"
        '{"reasoning": "...", "judgments": [{"sourceFile": "...", "onboardingFile": "...", '
        '"classification": "...", "disposition": "...", "rationale": "...", "evidenceRef": "..."}]}\n'
    )


def collect_hunk_ids(hunks_or_blocks: list[dict[str, Any]]) -> list[str]:
    """Every hunk id carried either directly or inside a mapped block."""

    ids: list[str] = []
    for hunk in hunks_or_blocks:
        if not isinstance(hunk, dict):
            continue
        if isinstance(hunk.get("coveredHunks"), list):
            ids.extend(
                str(covered["hunk_id"])
                for covered in hunk["coveredHunks"]
                if isinstance(covered, dict) and covered.get("hunk_id")
            )
        elif hunk.get("hunk_id"):
            ids.append(str(hunk["hunk_id"]))
    return ids


__all__ = [
    "Phase1CardPromptRequest",
    "Phase2aUnexplainedPromptRequest",
    "Phase2bHunkMapPromptRequest",
    "Phase2bInvariantPromptRequest",
    "Phase2bProofMapPromptRequest",
    "Phase2bSameFilePromptRequest",
    "Phase2bSynthesisPromptRequest",
    "Phase2eResidualPromptRequest",
    "Phase3DependentPromptRequest",
    "Phase5CoherenceRepairRequest",
    "Phase5PublishRepairRequest",
    "RepairPromptRequest",
    "build_phase1_card_prompt",
    "build_phase2a_unexplained_prompt",
    "build_phase2b_hunk_map_prompt",
    "build_phase2b_invariant_prompt",
    "build_phase2b_proof_hunk_map_prompt",
    "build_phase2b_same_file_prompt",
    "build_phase2b_sidecar_map_prompt",
    "build_phase2b_synthesis_prompt",
    "build_phase2c_family_prompt",
    "build_phase2c_membership_prompt",
    "build_phase2d_generic_prompt",
    "build_phase2e_residual_closure_prompt",
    "build_phase3_dependent_prompt",
    "build_phase4_conflict_reconcile_prompt",
    "build_phase4_missing_record_guard_prompt",
    "build_phase5_coherence_prompt",
    "build_phase5_coherence_publish_repair_prompt",
    "build_phase5_coherence_repair_prompt",
    "build_repair_prompt",
    "build_static_system_prompt",
    "collect_hunk_ids",
    "compute_template_sha256",
    "load_verbatim_skill_docs",
    "resolve_pinned_skill_root",
]
