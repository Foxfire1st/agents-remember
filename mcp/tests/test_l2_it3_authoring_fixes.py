"""Regression tests for dependent patch rerun idempotency, malformed patch guards,
dependent link cascade suppression, touched-record history guards, and retired-record keep."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import dependent_deferrals_test_support as dep_support
from agents_remember.application.knowledge_writer import Owner, WriteReport, WriteRequest
from agents_remember.application.knowledge_writer.writer import write_knowledge
from agents_remember.models.knowledge_files.writer_stamp import WriterStamp
from agents_remember.tasks.writer_stamps import StampOwner, StampRequest, stamp
from knowledge_writer_test_support import (
    ADMISSION,
    BASE_FAMILY,
    BASE_INVARIANT,
    CODE_FILE,
    LEAF_ID,
    TASK_ID,
    World,
    build_world,
    entry,
    git,
    read_json,
    tree_bytes,
)

BASE_INV_PATH = f"knowledge/invariants/{BASE_INVARIANT}-landing-pair.json"
BASE_FAM_PATH = f"knowledge/families/{BASE_FAMILY}-landing.json"
FIXED_AT = "2026-12-04T12:00:00Z"
SCOPE_KEYS = ["applicability", "conditions", "exclusions"]
FILE_LINK = {"kind": "file", "path": CODE_FILE}
UNRELATED_LINK = {"kind": "file", "path": dep_support.UNRELATED_CODE}
LAND_ANCHOR = {
    "kind": "anchor",
    "anchor": {"path": CODE_FILE, "locator": {"kind": "symbol", "value": "land_pair"}},
    "heading": "Core",
}
HELPER_ANCHOR = {
    "kind": "anchor",
    "anchor": {"path": CODE_FILE, "locator": {"kind": "symbol", "value": "Helper.check"}},
    "heading": "Helper",
}
INV_LINK = {"kind": "record", "id": BASE_INVARIANT}
FAM_LINK = {"kind": "record", "id": BASE_FAMILY}


def _fixed_stamp(leaf: str = LEAF_ID, task: str = TASK_ID) -> WriterStamp:
    return stamp(
        StampRequest(
            by="agent",
            role="curator",
            seat="seat-1",
            owner=StampOwner(task=task, kind="leaf", owner_id=leaf),
            at=FIXED_AT,
        ),
        None,
    )


def _commit_pinned(root: Path, message: str) -> str:
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "HOME": str(root),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_DATE": FIXED_AT,
        "GIT_COMMITTER_DATE": FIXED_AT,
    }
    for args in (["git", "add", "-A"], ["git", "commit", "-q", "-m", message]):
        res = subprocess.run(args, cwd=root, capture_output=True, text=True, check=False, env=env)
        assert res.returncode == 0, res.stderr
    return git(root, "rev-parse", "HEAD")


def _write(world: World, document: Any, **options: Any) -> WriteReport:
    leaf = str(options.get("leaf", LEAF_ID))
    task = str(options.get("task", TASK_ID))
    return write_knowledge(
        WriteRequest(
            memory_root=world.memory,
            code_root=world.code,
            owner=Owner(task=task, kind="leaf", id=leaf),
            handoff_path=str(options.get("handoff_path", "notes/handoff.json")),
            document=document,
            commit=bool(options.get("commit", True)),
            authorization="test-auth",
            coordination_root=world.root,
            repo_name=dep_support.REPO_NAME,
            code_base=options.get("code_base"),
            worklist={"items": []},
            stamp=_fixed_stamp(leaf, task),
        )
    )


def _dep_opts(code_base: str, leaf: str = dep_support.LEAF_50, **extra: Any) -> dict[str, Any]:
    return {"leaf": leaf, "task": dep_support.TASK_BUG, "code_base": code_base, **extra}


def _changed_row(subject: str, reason: str = "Updated.") -> dict[str, Any]:
    return {"subject": subject, "disposition": "changed", "reason": reason, "effect": "clarify"}


def _retired_row(subject: str, reason: str = "Retired.") -> dict[str, Any]:
    return {"subject": subject, "disposition": "retired", "reason": reason, "effect": "retire"}


def _dep_confirm(dep_id: str, **options: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "confirmed": {
            "task": options.get("leaf", dep_support.LEAF_50),
            "role": "curator",
            "statement": options.get("statement", "Re-confirmed at tip C."),
        },
    }
    for key in ("stands_on", "stands_on_patch"):
        if key in options:
            fields[key] = options[key]
    return {"key": "dep-upd", "kind": "dependent", "id": dep_id, "fields": fields}


def _seed_base_dependent(tmp_path: Path) -> tuple[World, str, str, Path]:
    world, code_base = dep_support.build_deferral_world(tmp_path)
    fields = {
        "document": dep_support.SETTINGS_DOC,
        "stands_on": [{**FILE_LINK, "heading": "Landing"}, LAND_ANCHOR, INV_LINK],
        "confirmed": {
            "task": dep_support.LEAF_ORIGIN,
            "role": "curator",
            "statement": "Initial confirmation.",
        },
    }
    rec = {"key": "dep-seed", "kind": "dependent", "slug": "settings-json", "fields": fields}
    res = _write(
        world,
        {"records": [rec]},
        leaf=dep_support.LEAF_ORIGIN,
        task=dep_support.TASK_BUG,
        code_base=code_base,
    )
    assert res.state == "written", res.render()
    _commit_pinned(world.memory, "seed base dependent")
    dep_path = dep_support.stored_dependent_path(world.memory)
    return world, code_base, json.loads(dep_path.read_text(encoding="utf-8"))["id"], dep_path


def _decision_fields(context: str = "Keep one canonical layout.", **extra: Any) -> dict[str, Any]:
    return {
        "status": "active",
        "context": context,
        "alternatives": [
            {"option": "Files in Git", "status": "chosen", "reason": "Inspectable and diffable."},
            {
                "option": "Local SQLite",
                "status": "rejected",
                "reason": "Binary merge conflicts.",
                "reconsider_when": "Git merges SQLite natively.",
            },
        ],
        "consequences": ["Every rule lives in canonical JSON."],
        "decider": "developer",
        "supersedes": [],
        "links": [{"relation": "explains", "target": BASE_INVARIANT}],
        "admission": {
            "criteria": ["real_alternatives", "constrains_future_work"],
            "justification": "Two storage architectures were evaluated.",
        },
        **extra,
    }


def _weakness_fields(statement: str = "Linear scan per call.") -> dict[str, Any]:
    return {
        "kind": "time",
        "statement": statement,
        "anchor": {"path": CODE_FILE, "locator": {"kind": "symbol", "value": "land_pair"}},
        "seen": {"task": "260928-MIK-L10", "role": "worker"},
        "state": "open",
    }


def _seed_titled_invariant(world: World) -> dict[str, Any]:
    scope = {
        "applicability": "Every landing.",
        "conditions": ["Both halves are present."],
        "exclusions": ["Dry runs."],
    }
    inv = entry(
        "E-TITLE",
        invariant_id=BASE_INVARIANT,
        statement="Code and memory land as one pair.",
        title="Landing pair",
        scope=scope,
        admission=ADMISSION,
    )
    res = _write(
        world,
        {"entries": [inv], "history": [_changed_row(BASE_INVARIANT)]},
        leaf="260928-MIK-L10",
    )
    assert res.state == "written", res.render()
    _commit_pinned(world.memory, "seed titled invariant")
    return read_json(world.memory, BASE_INV_PATH)


# -- stands_on_patch rerun idempotency and malformed shape guards ---------------------------------


def test_fix1_same_handoff_patch_rerun_twice_is_byte_identical_and_recaptures_live_tip(
    tmp_path: Path,
) -> None:
    world, code_base, dep_id, dep_path = _seed_base_dependent(tmp_path)
    patch = {
        "keep_unchanged": True,
        "remove": [LAND_ANCHOR],
        "update": [
            {
                "old": {**FILE_LINK, "heading": "Landing"},
                "new": {**FILE_LINK, "heading": "Landing v2"},
            },
            {"old": INV_LINK, "new": FAM_LINK},
        ],
        "add": [UNRELATED_LINK, HELPER_ANCHOR],
    }
    handoff = {
        "records": [_dep_confirm(dep_id, stands_on_patch=patch)],
        "history": [_changed_row(dep_id)],
    }

    run1 = _write(world, handoff, **_dep_opts(code_base))
    assert run1.state == "written", run1.render()
    bytes_after_1 = dep_path.read_bytes()

    # Exact same handoff.json committed a second time (without re-committing memory) is byte-identical.
    run2 = _write(world, handoff, **_dep_opts(code_base))
    assert run2.state == "written", run2.render()
    assert dep_path.read_bytes() == bytes_after_1

    # Changing code at tip C and rerunning the exact same handoff re-captures live blob/content.
    code_path = world.code / CODE_FILE
    code_path.write_text(
        code_path.read_text(encoding="utf-8").replace(
            "return (code, memory)", "return (code, memory)  # tip C"
        ),
        encoding="utf-8",
    )
    new_blob = git(world.code, "hash-object", CODE_FILE)
    run3 = _write(world, handoff, **_dep_opts(code_base))
    assert run3.state == "written", run3.render()
    written = json.loads(dep_path.read_text(encoding="utf-8"))
    assert written["stands_on"][0]["blob"] == new_blob
    assert written["stands_on"][-1]["anchor"]["blob"] == new_blob


def test_fix1_extended_rerun_adds_new_link_without_duplicating_already_added_link(
    tmp_path: Path,
) -> None:
    world, code_base, dep_id, dep_path = _seed_base_dependent(tmp_path)
    doc1 = {
        "records": [
            _dep_confirm(dep_id, stands_on_patch={"keep_unchanged": True, "add": [UNRELATED_LINK]})
        ],
        "history": [_changed_row(dep_id)],
    }
    doc2 = {
        "records": [
            _dep_confirm(
                dep_id,
                stands_on_patch={"keep_unchanged": True, "add": [UNRELATED_LINK, HELPER_ANCHOR]},
            )
        ],
        "history": [_changed_row(dep_id)],
    }
    assert _write(world, doc1, **_dep_opts(code_base)).state == "written"
    run2 = _write(world, doc2, **_dep_opts(code_base))
    assert run2.state == "written", run2.render()
    links = json.loads(dep_path.read_text(encoding="utf-8"))["stands_on"]
    assert len(links) == 5
    assert [link["kind"] for link in links[-2:]] == ["file", "anchor"]
    assert links[-2]["path"] == dep_support.UNRELATED_CODE
    assert links[-1]["anchor"]["locator"]["name"] == "Helper.check"


def test_fix1_sequential_sibling_handoffs_preserve_and_remove_added_link(tmp_path: Path) -> None:
    world, code_base, dep_id, dep_path = _seed_base_dependent(tmp_path)

    # handoff_1 adds UNRELATED_LINK.
    h1 = {
        "records": [
            _dep_confirm(dep_id, stands_on_patch={"keep_unchanged": True, "add": [UNRELATED_LINK]})
        ],
        "history": [_changed_row(dep_id)],
    }
    assert (
        _write(world, h1, **_dep_opts(code_base, handoff_path="notes/h1.json")).state == "written"
    )

    # handoff_2 updates another link -> UNRELATED_LINK from handoff_1 survives.
    h2 = {
        "records": [
            _dep_confirm(
                dep_id,
                stands_on_patch={
                    "keep_unchanged": True,
                    "update": [{"old": INV_LINK, "new": FAM_LINK}],
                },
            )
        ],
        "history": [_changed_row(dep_id)],
    }
    r2 = _write(world, h2, **_dep_opts(code_base, handoff_path="notes/h2.json"))
    assert r2.state == "written", r2.render()
    after_h2 = json.loads(dep_path.read_text(encoding="utf-8"))["stands_on"]
    assert any(
        link["kind"] == "file" and link["path"] == dep_support.UNRELATED_CODE for link in after_h2
    )
    assert any(link["kind"] == "record" and link["id"] == BASE_FAMILY for link in after_h2)

    # handoff_3 removes UNRELATED_LINK (added by handoff_1, absent from base) -> succeeds via Step 1.
    h3 = {
        "records": [
            _dep_confirm(
                dep_id, stands_on_patch={"keep_unchanged": True, "remove": [UNRELATED_LINK]}
            )
        ],
        "history": [_changed_row(dep_id)],
    }
    r3 = _write(world, h3, **_dep_opts(code_base, handoff_path="notes/h3.json"))
    assert r3.state == "written", r3.render()
    after_h3 = json.loads(dep_path.read_text(encoding="utf-8"))["stands_on"]
    assert not any(
        link["kind"] == "file" and link["path"] == dep_support.UNRELATED_CODE for link in after_h3
    )


def test_fix1_ambiguous_conflict_and_heading_conflict_refuse_fail_closed(tmp_path: Path) -> None:
    world, code_base, dep_id, _ = _seed_base_dependent(tmp_path)

    # Sibling handoff removes INV_LINK and changes FILE_LINK heading Landing -> Alt.
    h1 = {
        "records": [
            _dep_confirm(
                dep_id,
                stands_on_patch={
                    "keep_unchanged": True,
                    "remove": [INV_LINK],
                    "update": [
                        {
                            "old": {**FILE_LINK, "heading": "Landing"},
                            "new": {**FILE_LINK, "heading": "Alt"},
                        }
                    ],
                },
            )
        ],
        "history": [_changed_row(dep_id)],
    }
    assert _write(world, h1, **_dep_opts(code_base)).state == "written"
    mem_before = tree_bytes(world.memory)

    # Both old (INV_LINK) and new (FAM_LINK) are absent from cur -> refuse fail-closed.
    conflict_removed = {
        "records": [
            _dep_confirm(
                dep_id,
                stands_on_patch={
                    "keep_unchanged": True,
                    "update": [{"old": INV_LINK, "new": FAM_LINK}],
                },
            )
        ],
        "history": [_changed_row(dep_id)],
    }
    r_removed = _write(world, conflict_removed, **_dep_opts(code_base))
    assert r_removed.state == "refused"
    assert "neither old nor new link is present" in r_removed.render()
    assert tree_bytes(world.memory) == mem_before

    # Heading conflict: base had Landing, sibling changed to Alt, handoff tries Landing -> V2.
    conflict_heading = {
        "records": [
            _dep_confirm(
                dep_id,
                stands_on_patch={
                    "keep_unchanged": True,
                    "update": [
                        {
                            "old": {**FILE_LINK, "heading": "Landing"},
                            "new": {**FILE_LINK, "heading": "V2"},
                        }
                    ],
                },
            )
        ],
        "history": [_changed_row(dep_id)],
    }
    r_heading = _write(world, conflict_heading, **_dep_opts(code_base))
    assert r_heading.state == "refused"
    assert "neither old nor new link is present" in r_heading.render()
    assert tree_bytes(world.memory) == mem_before


def test_fix1_typo_base_collision_and_cur_heading_collision_refuse_fail_closed(
    tmp_path: Path,
) -> None:
    world, code_base, dep_id, _ = _seed_base_dependent(tmp_path)

    # Mutate cur so Step 2 fallback actually runs.
    h1 = {
        "records": [
            _dep_confirm(
                dep_id,
                stands_on_patch={
                    "keep_unchanged": True,
                    "add": [{**UNRELATED_LINK, "heading": "H1"}],
                },
            )
        ],
        "history": [_changed_row(dep_id)],
    }
    assert _write(world, h1, **_dep_opts(code_base)).state == "written"
    mem_before = tree_bytes(world.memory)

    cases = [
        (
            "typo-remove",
            {"keep_unchanged": True, "remove": [FAM_LINK]},
            "matches no existing 'stands_on' link",
        ),
        (
            "base-collision-add",
            {"keep_unchanged": True, "add": [INV_LINK]},
            "duplicate link target",
        ),
        (
            "cur-heading-collision-add",
            {"keep_unchanged": True, "add": [{**UNRELATED_LINK, "heading": "H2"}]},
            "duplicate link target",
        ),
    ]
    for label, patch, expected in cases:
        doc = {
            "records": [_dep_confirm(dep_id, stands_on_patch=patch)],
            "history": [_changed_row(dep_id)],
        }
        res = _write(world, doc, **_dep_opts(code_base))
        assert res.state == "refused", f"{label} should refuse"
        assert expected in res.render(), f"{label}: {res.render()}"
        assert tree_bytes(world.memory) == mem_before


def test_fix1_leaf_created_dependent_without_base_stays_strictly_fail_closed(
    tmp_path: Path,
) -> None:
    world, code_base = dep_support.build_deferral_world(tmp_path)
    create_rec = {
        "key": "dep-new",
        "kind": "dependent",
        "slug": "settings-json",
        "fields": {
            "document": dep_support.SETTINGS_DOC,
            "stands_on": [FILE_LINK],
            "confirmed": {
                "task": dep_support.LEAF_50,
                "role": "curator",
                "statement": "Created in this leaf.",
            },
        },
    }
    created = _write(world, {"records": [create_rec]}, **_dep_opts(code_base))
    assert created.state == "written", created.render()
    dep_id = created.records[0].id

    # Patch once (Step 1 against cur) succeeds; dependent still has no base_record in HEAD.
    patch_doc = {
        "records": [
            _dep_confirm(dep_id, stands_on_patch={"keep_unchanged": True, "add": [UNRELATED_LINK]})
        ],
    }
    assert _write(world, patch_doc, **_dep_opts(code_base)).state == "written"
    mem_before = tree_bytes(world.memory)

    # Rerunning the same patch when base_record is None MUST stay strictly fail-closed.
    rerun = _write(world, patch_doc, **_dep_opts(code_base))
    assert rerun.state == "refused"
    assert "duplicate link target" in rerun.render()
    assert tree_bytes(world.memory) == mem_before


# -- dependent confirmation failure cascade suppression -------------------------------------------


def test_fix2_broken_symbol_link_emits_only_link_refusal_with_zero_blob_cascade(
    tmp_path: Path,
) -> None:
    world, code_base, dep_id, _ = _seed_base_dependent(tmp_path)
    mem_before = tree_bytes(world.memory)
    missing_symbol = {
        "kind": "anchor",
        "anchor": {"path": CODE_FILE, "locator": {"kind": "symbol", "value": "no_such_symbol"}},
    }
    doc = {
        "records": [
            _dep_confirm(
                dep_id,
                stands_on=[FILE_LINK, missing_symbol, INV_LINK],
            )
        ],
        "history": [_changed_row(dep_id)],
    }
    res = _write(world, doc, **_dep_opts(code_base))
    assert res.state == "refused"
    assert tree_bytes(world.memory) == mem_before
    rendered = res.render()
    assert len(res.problems) == 1, rendered
    assert "no_such_symbol" in res.problems[0].message
    assert "file.blob" not in rendered
    assert "Field required" not in rendered

    # Unrelated problem on another record in the same handoff is NOT suppressed.
    bad_inv = {
        "key": "inv-bad",
        "kind": "invariant",
        "id": BASE_INVARIANT,
        "keep": ["title", *SCOPE_KEYS, "admission"],
        "fields": {"statement": "Missing title on untitled base."},
    }
    both = _write(
        world,
        {
            "records": [
                _dep_confirm(dep_id, stands_on=[FILE_LINK, missing_symbol]),
                bad_inv,
            ],
            "history": [_changed_row(dep_id), _changed_row(BASE_INVARIANT)],
        },
        **_dep_opts(code_base),
    )
    assert both.state == "refused"
    both_text = both.render()
    assert "no_such_symbol" in both_text
    assert "has no stored 'title' field" in both_text
    assert "file.blob" not in both_text and "Field required" not in both_text


# -- scoped fail-fast history guard for updated base decision/facet records -----------------------


def test_fix3_updated_base_decision_and_facet_require_history_row_while_new_and_weakness_do_not(
    tmp_path: Path,
) -> None:
    world = build_world(tmp_path)

    # Seed base DEC-*, base ASM-*, and base WKN-* records in HEAD.
    seed_dec = {"key": "d1", "kind": "decision", "slug": "layout", "fields": _decision_fields()}
    seed_asm = {
        "key": "a1",
        "kind": "assumption",
        "slug": "git-files",
        "fields": {
            "proposition": "Repository files are tracked in Git.",
            "basis": "Worktree checks rely on git object storage.",
            "links": [{"relation": "underlies", "target": BASE_INVARIANT}],
        },
    }
    seed_wkn = {"key": "w1", "kind": "weakness", "slug": "scan", "fields": _weakness_fields()}
    seeded = _write(world, {"records": [seed_dec, seed_asm, seed_wkn]}, leaf="260928-MIK-L10")
    assert seeded.state == "written", seeded.render()
    by_kind = {r.kind: r.id for r in seeded.records}
    dec_id, asm_id, wkn_id = by_kind["decision"], by_kind["assumption"], by_kind["weakness"]
    _commit_pinned(world.memory, "seed base decision, assumption, and weakness")
    mem_base = tree_bytes(world.memory)

    # (a) Updating base DEC-* or base ASM-* without history[] refuses fail-fast with exact remedy.
    upd_dec = {
        "key": "d-upd",
        "kind": "decision",
        "id": dec_id,
        "fields": _decision_fields("Updated context for single canonical layout."),
    }
    refused_dec = _write(world, {"records": [upd_dec]}, leaf="260928-MIK-L20")
    assert refused_dec.state == "refused"
    expected_dec = (
        f"updated base record {dec_id} has no satisfying history[] row "
        "(would open touched_record in memory_quality_check): add "
        f"{{subject: '{dec_id}', disposition: 'changed', effect: '...', reason: '...'}}"
    )
    assert expected_dec in refused_dec.render(), refused_dec.render()
    assert tree_bytes(world.memory) == mem_base

    upd_asm = {
        "key": "a-upd",
        "kind": "assumption",
        "id": asm_id,
        "fields": {
            "proposition": "Repository files are tracked in Git and UTF-8.",
            "basis": "Worktree checks rely on UTF-8 canonical JSON in git.",
            "links": [{"relation": "underlies", "target": BASE_INVARIANT}],
        },
    }
    refused_asm = _write(world, {"records": [upd_asm]}, leaf="260928-MIK-L20")
    assert refused_asm.state == "refused"
    assert f"updated base record {asm_id} has no satisfying history[] row" in refused_asm.render()
    assert tree_bytes(world.memory) == mem_base

    # Wrong disposition (no_impact on revised base DEC-*) also refuses fail-closed.
    wrong_disp = _write(
        world,
        {
            "records": [upd_dec],
            "history": [{"subject": dec_id, "disposition": "no_impact", "reason": "Wrong."}],
        },
        leaf="260928-MIK-L20",
    )
    assert wrong_disp.state == "refused"
    assert f"updated base record {dec_id} has no satisfying history[] row" in wrong_disp.render()
    assert tree_bytes(world.memory) == mem_base

    # (b) Updating base DEC-* WITH matching history[] changed row succeeds; a subsequent write with
    # that pre-existing open history row at the same revision also succeeds without repeating history.
    ok_dec = _write(
        world,
        {"records": [upd_dec], "history": [_changed_row(dec_id)]},
        leaf="260928-MIK-L20",
    )
    assert ok_dec.state == "written", ok_dec.render()
    ok_preexisting = _write(world, {"records": [upd_dec]}, leaf="260928-MIK-L20")
    assert ok_preexisting.state == "written", ok_preexisting.render()

    # (c) Creating a NEW DEC-* without history[] succeeds.
    new_dec = {
        "key": "d-new",
        "kind": "decision",
        "slug": "second-decision",
        "fields": _decision_fields("A fresh leaf decision."),
    }
    ok_new = _write(world, {"records": [new_dec]}, leaf="260928-MIK-L20")
    assert ok_new.state == "written", ok_new.render()

    # (d) Updating base WKN-* (weakness) without history[] succeeds (weaknesses are excluded).
    upd_wkn = {
        "key": "w-upd",
        "kind": "weakness",
        "id": wkn_id,
        "fields": _weakness_fields("Linear scan per call; still observed."),
    }
    ok_wkn = _write(world, {"records": [upd_wkn]}, leaf="260928-MIK-L20")
    assert ok_wkn.state == "written", ok_wkn.render()

    # Retiring base ASM-* WITH matching retired record row succeeds.
    ret_asm = {
        "key": "a-ret",
        "kind": "assumption",
        "id": asm_id,
        "fields": {**upd_asm["fields"], "status": "retired"},
    }
    ok_ret_asm = _write(
        world,
        {"records": [ret_asm], "history": [_retired_row(asm_id)]},
        leaf="260928-MIK-L20",
    )
    assert ok_ret_asm.state == "written", ok_ret_asm.render()


def _seed_base_decision_and_assumption(tmp_path: Path) -> tuple[World, str, str, str]:
    world = build_world(tmp_path)
    seed_dec = {"key": "d1", "kind": "decision", "slug": "layout", "fields": _decision_fields()}
    seed_asm = {
        "key": "a1",
        "kind": "assumption",
        "slug": "git-files",
        "fields": {
            "proposition": "Repository files are tracked in Git.",
            "basis": "Worktree checks rely on git object storage.",
            "links": [{"relation": "underlies", "target": BASE_INVARIANT}],
        },
    }
    seeded = _write(world, {"records": [seed_dec, seed_asm]}, leaf="260928-MIK-L10")
    assert seeded.state == "written", seeded.render()
    by_kind = {r.kind: r for r in seeded.records}
    dec_rec, asm_rec = by_kind["decision"], by_kind["assumption"]
    md_path = f"{dec_rec.path.removesuffix('.json')}.md"
    (world.memory / md_path).write_text("# Layout\n\nOriginal prose.\n", encoding="utf-8")
    _commit_pinned(world.memory, "seed base decision with markdown twin and assumption")
    return world, dec_rec.id, asm_rec.id, md_path


def test_fix3_refusal_emits_exact_changed_disposition(tmp_path: Path) -> None:
    world, dec_id, _asm_id, _md_path = _seed_base_decision_and_assumption(tmp_path)
    upd_dec = {
        "key": "d-upd",
        "kind": "decision",
        "id": dec_id,
        "fields": _decision_fields("Revision-bumping decision edit."),
    }
    refused = _write(world, {"records": [upd_dec]}, leaf="260928-MIK-L20")
    assert refused.state == "refused"
    expected = (
        f"updated base record {dec_id} has no satisfying history[] row "
        "(would open touched_record in memory_quality_check): add "
        f"{{subject: '{dec_id}', disposition: 'changed', effect: '...', reason: '...'}}"
    )
    assert expected in refused.render(), refused.render()


def test_fix3_refusal_emits_exact_retired_disposition(tmp_path: Path) -> None:
    world, _dec_id, asm_id, _md_path = _seed_base_decision_and_assumption(tmp_path)
    ret_asm = {
        "key": "a-ret",
        "kind": "assumption",
        "id": asm_id,
        "fields": {
            "proposition": "Repository files are tracked in Git.",
            "basis": "Worktree checks rely on git object storage.",
            "links": [{"relation": "underlies", "target": BASE_INVARIANT}],
            "status": "retired",
        },
    }
    refused = _write(world, {"records": [ret_asm]}, leaf="260928-MIK-L20")
    assert refused.state == "refused"
    expected = (
        f"updated base record {asm_id} has no satisfying history[] row "
        "(would open touched_record in memory_quality_check): add "
        f"{{subject: '{asm_id}', disposition: 'retired', effect: 'retire', reason: '...'}}"
    )
    assert expected in refused.render(), refused.render()


def test_fix3_refusal_emits_exact_no_impact_disposition(tmp_path: Path) -> None:
    world, dec_id, _asm_id, md_path = _seed_base_decision_and_assumption(tmp_path)
    # Same-revision Markdown twin edit with identical JSON fields requires a no_impact row.
    (world.memory / md_path).write_text("# Layout\n\nClarified prose only.\n", encoding="utf-8")
    same_dec = {"key": "d-same", "kind": "decision", "id": dec_id, "fields": _decision_fields()}
    refused = _write(world, {"records": [same_dec]}, leaf="260928-MIK-L20")
    assert refused.state == "refused"
    expected = (
        f"updated base record {dec_id} has no satisfying history[] row "
        "(would open touched_record in memory_quality_check): add "
        f"{{subject: '{dec_id}', disposition: 'no_impact', reason: '...'}}"
    )
    assert expected in refused.render(), refused.render()

    ok = _write(
        world,
        {
            "records": [same_dec],
            "history": [{"subject": dec_id, "disposition": "no_impact", "reason": "Prose only."}],
        },
        leaf="260928-MIK-L20",
    )
    assert ok.state == "written", ok.render()


def test_fix3_unreadable_scoped_side_emits_visible_report_note(tmp_path: Path) -> None:
    world, dec_id, _asm_id, _md_path = _seed_base_decision_and_assumption(tmp_path)
    history_dir = world.memory / "knowledge/history"
    history_dir.mkdir(parents=True, exist_ok=True)
    # Attempt 1 is corrupt on disk while attempt 2 is the active write target, so scoped candidate
    # parsing raises KnowledgeSideUnreadable and surfaces a visible note in report.notes.
    (history_dir / "260928-MIK-L20.json").write_text("{not valid json", encoding="utf-8")
    (history_dir / "260928-MIK-L20-attempt-2.json").write_text(
        json.dumps(
            {
                "schema": "ar-history/v1",
                "leaf": "260928-MIK-L20",
                "attempt": 2,
                "closed": False,
                "rows": [],
            }
        ),
        encoding="utf-8",
    )
    upd_dec = {
        "key": "d-upd",
        "kind": "decision",
        "id": dec_id,
        "fields": _decision_fields("Revision-bumping decision edit."),
    }
    report = _write(world, {"records": [upd_dec]}, leaf="260928-MIK-L20")
    assert report.state == "refused"
    assert any(
        "touched_record history pre-check skipped because scoped memory side was unreadable ("
        in note
        and "memory_quality_check will still enforce touched_record rows" in note
        for note in report.notes
    ), report.notes


# -- explicit keep refusal on retired base records without explicit status ------------------------


def test_fix4_keep_retires_active_records_and_refuses_retired_base_without_explicit_status(
    tmp_path: Path,
) -> None:
    world = build_world(tmp_path)
    _seed_titled_invariant(world)

    # (1) Retiring an active invariant and active family via keep + explicit status="retired" works.
    inv_keep = ["title", "statement", *SCOPE_KEYS, "admission"]
    fam_keep = ["title", "guarantee", "members", "routes", "admission"]
    retire_doc = {
        "records": [
            {
                "key": "inv-ret",
                "kind": "invariant",
                "id": BASE_INVARIANT,
                "keep": inv_keep,
                "fields": {"status": "retired"},
            },
            {
                "key": "fam-ret",
                "kind": "family",
                "id": BASE_FAMILY,
                "keep": fam_keep,
                "fields": {"status": "retired"},
            },
        ],
        "history": [
            {
                "subject": BASE_INVARIANT,
                "disposition": "deleted",
                "effect": "retire",
                "reason": "Retired.",
            },
            {
                "subject": BASE_FAMILY,
                "disposition": "retired",
                "reason": "Retired.",
                "examined": [BASE_INVARIANT],
            },
        ],
    }
    retired = _write(world, retire_doc, leaf="260928-MIK-L30")
    assert retired.state == "written", retired.render()
    assert read_json(world.memory, BASE_INV_PATH)["status"] == "retired"
    assert read_json(world.memory, BASE_FAM_PATH)["status"] == "retired"
    _commit_pinned(world.memory, "retired invariant and family")
    mem_retired = tree_bytes(world.memory)

    # (2) Updating a retired base invariant or family via records[] + keep WITHOUT status refuses.
    inv_no_status = {
        "records": [
            {
                "key": "inv-unret",
                "kind": "invariant",
                "id": BASE_INVARIANT,
                "keep": ["title", *SCOPE_KEYS, "admission"],
                "fields": {"statement": "Attempt to edit retired invariant without status."},
            }
        ],
        "history": [_changed_row(BASE_INVARIANT)],
    }
    r_inv = _write(world, inv_no_status, leaf="260928-MIK-L31")
    assert r_inv.state == "refused"
    assert (
        f"cannot use 'keep' on retired record {BASE_INVARIANT} without explicit 'status' in "
        "'fields' (status is unkeepable)"
    ) in r_inv.render()
    assert tree_bytes(world.memory) == mem_retired

    fam_no_status = {
        "records": [
            {
                "key": "fam-unret",
                "kind": "family",
                "id": BASE_FAMILY,
                "keep": ["title", "members", "routes", "admission"],
                "fields": {"guarantee": "Attempt to edit retired family without status."},
            }
        ],
        "history": [{**_changed_row(BASE_FAMILY), "examined": [BASE_INVARIANT]}],
    }
    r_fam = _write(world, fam_no_status, leaf="260928-MIK-L31")
    assert r_fam.state == "refused"
    assert (
        f"cannot use 'keep' on retired record {BASE_FAMILY} without explicit 'status' in "
        "'fields' (status is unkeepable)"
    ) in r_fam.render()
    assert tree_bytes(world.memory) == mem_retired

    # (3) Updating a retired base invariant via keep WITH explicit status="retired" succeeds.
    inv_keep_retired = {
        "records": [
            {
                "key": "inv-stay-ret",
                "kind": "invariant",
                "id": BASE_INVARIANT,
                "keep": ["title", *SCOPE_KEYS, "admission"],
                "fields": {
                    "statement": "Clarified retired invariant note.",
                    "status": "retired",
                },
            }
        ],
        "history": [_changed_row(BASE_INVARIANT)],
    }
    r_stay = _write(world, inv_keep_retired, leaf="260928-MIK-L31")
    assert r_stay.state == "written", r_stay.render()
    assert read_json(world.memory, BASE_INV_PATH)["status"] == "retired"


# -- malformed stands_on_patch crash guards and target-reusing idempotent reruns ------------------


def test_malformed_stands_on_patch_shapes_refuse_without_uncaught_exceptions(
    tmp_path: Path,
) -> None:
    world, code_base, dep_id, _dep_path = _seed_base_dependent(tmp_path)
    mem_before = tree_bytes(world.memory)
    malformed_cases: list[tuple[str, dict[str, Any], str]] = [
        (
            "update-non-mapping-item",
            {"keep_unchanged": True, "update": ["not-a-dict"]},
            "JSON object",
        ),
        ("remove-int", {"keep_unchanged": True, "remove": 123}, "'remove' must be a list"),
        ("remove-none", {"keep_unchanged": True, "remove": None}, "'remove' must be a list"),
        ("add-str", {"keep_unchanged": True, "add": "bad"}, "'add' must be a list"),
        ("update-int", {"keep_unchanged": True, "update": 42}, "'update' must be a list"),
        (
            "update-unknown-key",
            {
                "keep_unchanged": True,
                "update": [{"old": INV_LINK, "new": FAM_LINK, "extra": True}],
            },
            "unknown update key(s)",
        ),
    ]
    for label, patch, expected in malformed_cases:
        doc = {
            "records": [_dep_confirm(dep_id, stands_on_patch=patch)],
            "history": [_changed_row(dep_id)],
        }
        report = _write(world, doc, **_dep_opts(code_base))
        assert report.state == "refused", f"{label} should refuse"
        assert report.problems and expected in report.render(), f"{label}: {report.render()}"
        assert tree_bytes(world.memory) == mem_before


def test_target_reusing_remove_and_update_rerun_idempotent_and_refuses_deleted_conflict(
    tmp_path: Path,
) -> None:
    world, code_base, dep_id, dep_path = _seed_base_dependent(tmp_path)
    # Base stands_on: [FILE_LINK(Landing), LAND_ANCHOR, INV_LINK].
    # Patch removes LAND_ANCHOR (b) and updates INV_LINK (a) -> LAND_ANCHOR (b).
    patch = {
        "keep_unchanged": True,
        "remove": [LAND_ANCHOR],
        "update": [{"old": INV_LINK, "new": LAND_ANCHOR}],
    }
    handoff = {
        "records": [_dep_confirm(dep_id, stands_on_patch=patch)],
        "history": [_changed_row(dep_id)],
    }
    run1 = _write(world, handoff, **_dep_opts(code_base))
    assert run1.state == "written", run1.render()
    bytes_1 = dep_path.read_bytes()
    run2 = _write(world, handoff, **_dep_opts(code_base))
    assert run2.state == "written", run2.render()
    assert dep_path.read_bytes() == bytes_1

    # Sibling conflict: deleting both a and b from a fresh seeded base refuses fail-closed.
    world2, code_base2, dep_id2, _ = _seed_base_dependent(tmp_path / "conflict")
    sibling = {
        "records": [
            _dep_confirm(
                dep_id2, stands_on_patch={"keep_unchanged": True, "remove": [LAND_ANCHOR, INV_LINK]}
            )
        ],
        "history": [_changed_row(dep_id2)],
    }
    assert _write(world2, sibling, **_dep_opts(code_base2)).state == "written"
    mem_before = tree_bytes(world2.memory)
    refused = _write(
        world2,
        {
            "records": [_dep_confirm(dep_id2, stands_on_patch=patch)],
            "history": [_changed_row(dep_id2)],
        },
        **_dep_opts(code_base2),
    )
    assert refused.state == "refused"
    assert "neither old nor new link is present" in refused.render()
    assert tree_bytes(world2.memory) == mem_before


def test_target_reusing_chained_updates_rerun_idempotent_and_refuses_conflicts(
    tmp_path: Path,
) -> None:
    world, code_base, dep_id, dep_path = _seed_base_dependent(tmp_path)
    # Chained update: INV_LINK (a) -> LAND_ANCHOR (b), LAND_ANCHOR (b) -> FAM_LINK (c).
    patch = {
        "keep_unchanged": True,
        "update": [
            {"old": INV_LINK, "new": LAND_ANCHOR},
            {"old": LAND_ANCHOR, "new": FAM_LINK},
        ],
    }
    handoff = {
        "records": [_dep_confirm(dep_id, stands_on_patch=patch)],
        "history": [_changed_row(dep_id)],
    }
    run1 = _write(world, handoff, **_dep_opts(code_base))
    assert run1.state == "written", run1.render()
    bytes_1 = dep_path.read_bytes()
    run2 = _write(world, handoff, **_dep_opts(code_base))
    assert run2.state == "written", run2.render()
    assert dep_path.read_bytes() == bytes_1

    # Conflict 1: cur = [..., a, b, c] (sibling added c; neither update applied -> collides on c).
    world_c1, cb_c1, dep_c1, _ = _seed_base_dependent(tmp_path / "c1")
    add_c = {
        "records": [
            _dep_confirm(dep_c1, stands_on_patch={"keep_unchanged": True, "add": [FAM_LINK]})
        ],
        "history": [_changed_row(dep_c1)],
    }
    assert _write(world_c1, add_c, **_dep_opts(cb_c1)).state == "written"
    mem_c1 = tree_bytes(world_c1.memory)
    ref_c1 = _write(
        world_c1,
        {
            "records": [_dep_confirm(dep_c1, stands_on_patch=patch)],
            "history": [_changed_row(dep_c1)],
        },
        **_dep_opts(cb_c1),
    )
    assert ref_c1.state == "refused" and "duplicate link target" in ref_c1.render()
    assert tree_bytes(world_c1.memory) == mem_c1

    # Conflict 2: cur = [..., b] (c deleted after Run 1 -> refuses fail-closed).
    drop_c = {
        "records": [
            _dep_confirm(dep_id, stands_on_patch={"keep_unchanged": True, "remove": [FAM_LINK]})
        ],
        "history": [_changed_row(dep_id)],
    }
    assert _write(world, drop_c, **_dep_opts(code_base)).state == "written"
    mem_c2 = tree_bytes(world.memory)
    ref_c2 = _write(world, handoff, **_dep_opts(code_base))
    assert ref_c2.state == "refused"
    assert tree_bytes(world.memory) == mem_c2


def test_target_reusing_update_and_readd_old_target_rerun_idempotent(tmp_path: Path) -> None:
    world, code_base, dep_id, dep_path = _seed_base_dependent(tmp_path)
    # update[INV_LINK (a) -> FAM_LINK (b)] + add[INV_LINK (a)].
    patch = {
        "keep_unchanged": True,
        "update": [{"old": INV_LINK, "new": FAM_LINK}],
        "add": [INV_LINK],
    }
    handoff = {
        "records": [_dep_confirm(dep_id, stands_on_patch=patch)],
        "history": [_changed_row(dep_id)],
    }
    run1 = _write(world, handoff, **_dep_opts(code_base))
    assert run1.state == "written", run1.render()
    bytes_1 = dep_path.read_bytes()
    run2 = _write(world, handoff, **_dep_opts(code_base))
    assert run2.state == "written", run2.render()
    assert dep_path.read_bytes() == bytes_1
