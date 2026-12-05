"""Parity and fail-closed tests for dependent stands_on_patch and explicit record keep."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import dependent_deferrals_test_support as dep_support
import pytest
from agents_remember.application import knowledge_write_route
from agents_remember.application.knowledge_worklist.leaf import WORKLIST_FILE_NAME
from agents_remember.application.knowledge_writer import Owner, WriteReport, WriteRequest
from agents_remember.application.knowledge_writer.deferrals import is_deferral_only_fields
from agents_remember.application.knowledge_writer.handoff import read_handoff
from agents_remember.application.knowledge_writer.writer import write_knowledge
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.mcp.tools.knowledge import WriteToolRequest, knowledge_write_payload
from agents_remember.models.knowledge_files.writer_stamp import WriterStamp
from agents_remember.tasks.writer_stamps import StampOwner, StampRequest, stamp
from knowledge_writer_test_support import (
    ADMISSION,
    BASE_FAMILY,
    BASE_INVARIANT,
    CODE_FILE,
    LEAF_ID,
    SCOPE,
    TASK_ID,
    World,
    build_world,
    entry,
    git,
    read_json,
    target,
    tree_bytes,
)

BASE_INV_PATH = f"knowledge/invariants/{BASE_INVARIANT}-landing-pair.json"
BASE_FAM_PATH = f"knowledge/families/{BASE_FAMILY}-landing.json"
FIXED_AT = "2026-12-04T12:00:00Z"
SCOPE_KEYS = ["applicability", "conditions", "exclusions"]
FILE_LINK = {"kind": "file", "path": CODE_FILE}
UNRELATED_LINK = {"kind": "file", "path": dep_support.UNRELATED_CODE}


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


def _write(world: World, document: Any, **options: Any) -> WriteReport:
    leaf = str(options.get("leaf", LEAF_ID))
    task = str(options.get("task", TASK_ID))
    return write_knowledge(
        WriteRequest(
            memory_root=world.memory,
            code_root=world.code,
            owner=Owner(task=task, kind="leaf", id=leaf),
            handoff_path="notes/handoff.json",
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


def _write_mcp(world: World, tmp_path: Path, document: dict[str, Any]) -> dict[str, Any]:
    return knowledge_write_payload(
        WriteToolRequest(
            contract_path=str(world.contract),
            handoff=document,
            handoff_name="notes/handoff.json",
            authorization_ref=LEAF_ID,
            commit=True,
        ),
        McpRuntimeConfig(
            config_path=tmp_path / "settings.json",
            coordination_root=world.root,
            workspace_root=tmp_path,
            transcript_root=tmp_path / "logs",
        ),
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


def _clone_world(src: World, dst_root: Path) -> World:
    shutil.copytree(src.root, dst_root)
    contract = dst_root / "task/contract.md"
    contract.write_text(
        contract.read_text(encoding="utf-8").replace(str(src.root), str(dst_root)),
        encoding="utf-8",
    )
    return World(
        root=dst_root,
        code=dst_root / "code",
        memory=dst_root / "memory",
        task_root=dst_root / "task",
        contract=contract,
    )


def _paired_rich_worlds(tmp_path: Path) -> tuple[World, World, str, str, Path, Path]:
    world_patch, code_base = dep_support.build_deferral_world(tmp_path / "patch")
    dep_id, path_a = _seed_rich_dependent(world_patch, code_base)
    world_full = _clone_world(world_patch, tmp_path / "full")
    path_b = world_full.memory / path_a.relative_to(world_patch.memory)
    return world_patch, world_full, code_base, dep_id, path_a, path_b


def _rich_links() -> list[dict[str, Any]]:
    return [
        {"kind": "file", "path": CODE_FILE, "heading": "Landing"},
        {
            "kind": "anchor",
            "anchor": {"path": CODE_FILE, "locator": {"kind": "symbol", "value": "land_pair"}},
            "heading": "Core",
        },
        {"kind": "record", "id": BASE_INVARIANT},
        {"kind": "record", "id": BASE_FAMILY},
    ]


def _seed_rich_dependent(world: World, code_base: str) -> tuple[str, Path]:
    fields = {
        "document": dep_support.SETTINGS_DOC,
        "stands_on": _rich_links(),
        "confirmed": {
            "task": dep_support.LEAF_ORIGIN,
            "role": "curator",
            "statement": "Initial confirmation.",
        },
    }
    rec = {"key": "dep-rich", "kind": "dependent", "slug": "settings-json", "fields": fields}
    report = _write(
        world,
        {"records": [rec]},
        leaf=dep_support.LEAF_ORIGIN,
        task=dep_support.TASK_BUG,
        code_base=code_base,
    )
    assert report.state == "written", report.render()
    _commit_pinned(world.memory, "seed rich dependent")
    dep_path = dep_support.stored_dependent_path(world.memory)
    return json.loads(dep_path.read_text(encoding="utf-8"))["id"], dep_path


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
    report = _write(
        world, {"entries": [inv], "history": [_changed_row(BASE_INVARIANT)]}, leaf="260928-MIK-L10"
    )
    assert report.state == "written", report.render()
    _commit_pinned(world.memory, "seed titled invariant")
    return read_json(world.memory, BASE_INV_PATH)


def _dep_confirm(dep_id: str, **options: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "confirmed": {
            "task": dep_support.LEAF_50,
            "role": "curator",
            "statement": options.get("statement", "Re-confirmed at tip C."),
        },
        **dict(options.get("extra") or {}),
    }
    for key in ("stands_on", "stands_on_patch"):
        if key in options:
            fields[key] = options[key]
    return {"key": "dep-upd", "kind": "dependent", "id": dep_id, "fields": fields}


def _rec(
    kind: str,
    fields: dict[str, Any],
    *,
    record_id: str | None = None,
    slug: str | None = None,
    keep: Any = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {"key": f"rec-{kind}", "kind": kind, "fields": fields}
    if record_id is not None:
        item["id"] = record_id
    if slug is not None:
        item["slug"] = slug
    if keep is not None:
        item["keep"] = keep
    return item


def _changed_row(subject: str) -> dict[str, Any]:
    return {"subject": subject, "disposition": "changed", "reason": "Updated.", "effect": "clarify"}


def _edit_code_file(world: World) -> str:
    code_path = world.code / CODE_FILE
    text = code_path.read_text(encoding="utf-8").replace(
        "return (code, memory)", "return (code, memory)  # updated at C"
    )
    code_path.write_text(text, encoding="utf-8")
    return git(world.code, "hash-object", CODE_FILE)


def _dep_write_opts(code_base: str, leaf: str = dep_support.LEAF_50) -> dict[str, Any]:
    return {"leaf": leaf, "task": dep_support.TASK_BUG, "code_base": code_base}


def _dep_rec(
    fields: dict[str, Any], *, record_id: str | None = "DPD-1", slug: str | None = None
) -> dict[str, Any]:
    return _rec("dependent", fields, record_id=record_id, slug=slug)


def _inv_rec(
    fields: dict[str, Any],
    keep: Any = None,
    *,
    record_id: str | None = BASE_INVARIANT,
    slug: str | None = None,
) -> dict[str, Any]:
    return _rec("invariant", fields, record_id=record_id, slug=slug, keep=keep)


def _paired_titled_worlds(tmp_path: Path) -> tuple[World, World, dict[str, Any]]:
    world_a = build_world(tmp_path / "a")
    base = _seed_titled_invariant(world_a)
    return world_a, _clone_world(world_a, tmp_path / "b"), base


def _inv_doc(record: dict[str, Any]) -> dict[str, Any]:
    return {"records": [record], "history": [_changed_row(BASE_INVARIANT)]}


def _ent_doc(item: dict[str, Any]) -> dict[str, Any]:
    return {"entries": [item], "history": [_changed_row(BASE_INVARIANT)]}


def _assert_same_inv(world_a: World, world_b: World) -> None:
    assert (world_a.memory / BASE_INV_PATH).read_bytes() == (
        world_b.memory / BASE_INV_PATH
    ).read_bytes()


def _assert_read_refused(document: dict[str, Any], expected: str) -> None:
    _, problems = read_handoff(document)
    assert problems and any(expected in p.render() for p in problems), problems


# -- stands_on_patch parity tests -----------------------------------------------------------------


def test_stands_on_patch_recaptures_changed_blobs_byte_identically_to_full_stands_on(
    tmp_path: Path,
) -> None:
    world_patch, world_full, code_base, dep_id, path_a, path_b = _paired_rich_worlds(tmp_path)
    code_head = git(world_patch.code, "rev-parse", "HEAD")
    assert code_head == git(world_full.code, "rev-parse", "HEAD") == code_base
    old_doc = json.loads(path_a.read_text(encoding="utf-8"))
    old_blob, old_content = (
        old_doc["stands_on"][0]["blob"],
        old_doc["stands_on"][1]["anchor"]["content"],
    )

    new_blob_a, new_blob_b = _edit_code_file(world_patch), _edit_code_file(world_full)
    assert new_blob_a == new_blob_b != old_blob

    doc_patch = {
        "records": [_dep_confirm(dep_id, stands_on_patch={"keep_unchanged": True})],
        "history": [_changed_row(dep_id)],
    }
    doc_full = {
        "records": [_dep_confirm(dep_id, stands_on=_rich_links())],
        "history": [_changed_row(dep_id)],
    }
    res_patch = _write(world_patch, doc_patch, **_dep_write_opts(code_base))
    res_full = _write(world_full, doc_full, **_dep_write_opts(code_base))
    assert res_patch.state == "written", res_patch.render()
    assert res_full.state == "written", res_full.render()
    written_patch = json.loads(path_a.read_text(encoding="utf-8"))
    assert written_patch["confirmed"]["commit"] == code_head
    assert written_patch["stands_on"][0]["blob"] == new_blob_a
    assert written_patch["stands_on"][1]["anchor"]["blob"] == new_blob_a
    assert written_patch["stands_on"][1]["anchor"]["content"] != old_content
    assert "stands_on_patch" not in written_patch
    assert path_a.read_bytes() == path_b.read_bytes()


def test_stands_on_patch_captures_same_handoff_revisions_byte_identically(tmp_path: Path) -> None:
    world_patch, world_full, code_base, dep_id, path_a, path_b = _paired_rich_worlds(tmp_path)
    code_head = git(world_patch.code, "rev-parse", "HEAD")
    assert code_head == git(world_full.code, "rev-parse", "HEAD") == code_base

    inv_entry = entry(
        "E-REV",
        invariant_id=BASE_INVARIANT,
        statement="Code and memory always land together.",
        keep=SCOPE_KEYS,
    )
    fam_rec = _rec(
        "family",
        {"guarantee": "Every landing records one atomic pair."},
        record_id=BASE_FAMILY,
        keep=["title", "members", "routes", "admission"],
    )
    rows = [
        _changed_row(BASE_INVARIANT),
        {**_changed_row(BASE_FAMILY), "examined": [BASE_INVARIANT]},
        _changed_row(dep_id),
    ]

    # Place dependent before fam_rec in records[] to verify dependent ordering captures rev 2.
    doc_patch = {
        "entries": [inv_entry],
        "records": [_dep_confirm(dep_id, stands_on_patch={"keep_unchanged": True}), fam_rec],
        "history": rows,
    }
    doc_full = {
        "entries": [inv_entry],
        "records": [_dep_confirm(dep_id, stands_on=_rich_links()), fam_rec],
        "history": rows,
    }
    res_patch = _write(world_patch, doc_patch, **_dep_write_opts(code_base))
    res_full = _write(world_full, doc_full, **_dep_write_opts(code_base))
    assert res_patch.state == "written", res_patch.render()
    assert res_full.state == "written", res_full.render()
    written = json.loads(path_a.read_text(encoding="utf-8"))
    assert written["confirmed"]["commit"] == code_head
    by_id = {
        link["id"]: link["revision"] for link in written["stands_on"] if link["kind"] == "record"
    }
    assert by_id == {BASE_INVARIANT: 2, BASE_FAMILY: 2}
    assert path_a.read_bytes() == path_b.read_bytes()


def test_stands_on_patch_add_remove_update_with_headings_and_handoff_handles(
    tmp_path: Path,
) -> None:
    world_patch, world_full, code_base, dep_id, path_a, path_b = _paired_rich_worlds(tmp_path)
    code_head = git(world_patch.code, "rev-parse", "HEAD")
    assert code_head == git(world_full.code, "rev-parse", "HEAD") == code_base

    new_inv = entry("E-NEW", target=[target("Helper.check")], scope=SCOPE, admission=ADMISSION)
    fam_upd = {
        "key": "fam-handle",
        "kind": "family",
        "id": BASE_FAMILY,
        "keep": ["title", "guarantee", "routes", "admission"],
        "fields": {"members": [BASE_INVARIANT, "handoff:E-NEW"]},
    }
    helper_anchor = {
        "kind": "anchor",
        "anchor": {"path": CODE_FILE, "locator": {"kind": "symbol", "value": "Helper.check"}},
        "heading": "Helper",
    }
    patch = {
        "keep_unchanged": True,
        "remove": [_rich_links()[1]],
        "update": [
            {
                "old": {**FILE_LINK, "heading": "Landing"},
                "new": {**FILE_LINK, "heading": "Landing v2"},
            },
            {
                "old": {"kind": "record", "id": "handoff:fam-handle"},
                "new": {"kind": "record", "id": "handoff:fam-handle", "heading": "Family"},
            },
        ],
        "add": [
            UNRELATED_LINK,
            helper_anchor,
            {"kind": "record", "id": "handoff:E-NEW", "heading": "New Rule"},
        ],
    }
    full_links = [
        {**FILE_LINK, "heading": "Landing v2"},
        {"kind": "record", "id": BASE_INVARIANT},
        {"kind": "record", "id": "handoff:fam-handle", "heading": "Family"},
        UNRELATED_LINK,
        helper_anchor,
        {"kind": "record", "id": "handoff:E-NEW", "heading": "New Rule"},
    ]
    fam_row = {
        "subject": BASE_FAMILY,
        "disposition": "assigned",
        "reason": "Added new member.",
        "examined": [BASE_INVARIANT, "handoff:E-NEW"],
    }
    res_patch = _write(
        world_patch,
        {
            "entries": [new_inv],
            "records": [fam_upd, _dep_confirm(dep_id, stands_on_patch=patch)],
            "history": [fam_row, _changed_row(dep_id)],
        },
        **_dep_write_opts(code_base),
    )
    res_full = _write(
        world_full,
        {
            "entries": [new_inv],
            "records": [fam_upd, _dep_confirm(dep_id, stands_on=full_links)],
            "history": [fam_row, _changed_row(dep_id)],
        },
        **_dep_write_opts(code_base),
    )
    assert res_patch.state == "written", res_patch.render()
    assert res_full.state == "written", res_full.render()
    assert json.loads(path_a.read_text(encoding="utf-8"))["confirmed"]["commit"] == code_head
    new_id_a = next(r.id for r in res_patch.records if r.handoff_entry == "E-NEW")
    new_id_b = next(r.id for r in res_full.records if r.handoff_entry == "E-NEW")
    assert path_a.read_bytes() == path_b.read_bytes().replace(new_id_b.encode(), new_id_a.encode())


def test_stands_on_patch_with_deferrals_requires_confirmed_and_resolves_when_edited(
    tmp_path: Path,
) -> None:
    assert is_deferral_only_fields({"defer": {"reason": "r"}}) is True
    assert not is_deferral_only_fields({"stands_on_patch": {"keep_unchanged": True}, "defer": {}})

    world, code_base = dep_support.build_deferral_world(tmp_path)
    dep_id = dep_support.create_dependent(world, code_base=code_base)["id"]
    spec = dep_support.defer_spec("Section", "Wait for L60.", {"task": dep_support.LEAF_60})
    r_def = dep_support.write_dep(
        world,
        [dep_support.defer_op(dep_id, spec)],
        rows=[dep_support.row_op(dep_id, "deferred")],
        code_base=code_base,
    )
    assert r_def.state == "written", r_def.render()
    dfr_id = dep_support.stored_dependent(world.memory)["deferrals"][0]["id"]
    _commit_pinned(world.memory, "seeded deferral")

    mem_before = tree_bytes(world.memory)
    bad_rec = _rec(
        "dependent", {"stands_on_patch": {"keep_unchanged": True}, "defer": spec}, record_id=dep_id
    )
    refused = _write(
        world,
        {"records": [bad_rec], "history": [dep_support.row_op(dep_id, "deferred")]},
        **_dep_write_opts(code_base, dep_support.LEAF_51),
    )
    assert refused.state == "refused" and tree_bytes(world.memory) == mem_before

    (world.code / dep_support.SETTINGS_DOC).write_text("# Settings\n\nUpdated.\n", encoding="utf-8")
    resolved = _write(
        world,
        {
            "records": [
                _dep_confirm(
                    dep_id,
                    stands_on_patch={"keep_unchanged": True},
                    extra={"resolveDeferrals": [dfr_id]},
                )
            ],
            "history": [_changed_row(dep_id)],
        },
        **_dep_write_opts(code_base, dep_support.LEAF_51),
    )
    assert resolved.state == "written", resolved.render()
    assert "deferrals" not in dep_support.stored_dependent(world.memory)


# -- stands_on_patch fail-closed refusals ---------------------------------------------------------


def test_stands_on_patch_parse_time_shape_refusals() -> None:
    ok: dict[str, Any] = {"keep_unchanged": True}
    bad_upd = [{"old": FILE_LINK, "new": FILE_LINK, "x": 1}]
    new_fields = {"document": dep_support.SETTINGS_DOC, "stands_on_patch": ok}
    cases: list[tuple[dict[str, Any], str]] = [
        (_rec("family", {"stands_on_patch": ok}, record_id=BASE_FAMILY), "only to 'dependent'"),
        (_dep_rec({"stands_on": [FILE_LINK], "stands_on_patch": ok}), "never both"),
        (_dep_rec(new_fields, record_id=None, slug="s"), "'id' is required"),
        (_dep_rec({"stands_on_patch": {}}), "must be explicitly true"),
        (_dep_rec({"stands_on_patch": {"keep_unchanged": False}}), "must be explicitly true"),
        (_dep_rec({"stands_on_patch": {"keep_unchanged": 1}}), "must be explicitly true"),
        (_dep_rec({"stands_on_patch": "bad"}), "must be a JSON object"),
        (_dep_rec({"stands_on_patch": {**ok, "replace": []}}), "unknown stands_on_patch key(s)"),
        (_dep_rec({"stands_on_patch": {**ok, "add": CODE_FILE}}), "'add' must be a list"),
        (_dep_rec({"stands_on_patch": {**ok, "remove": {}}}), "'remove' must be a list"),
        (_dep_rec({"stands_on_patch": {**ok, "update": {}}}), "'update' must be a list"),
        (_dep_rec({"stands_on_patch": {**ok, "update": [{"old": FILE_LINK}]}}), "requires 'new'"),
        (_dep_rec({"stands_on_patch": {**ok, "update": bad_upd}}), "unknown update key(s)"),
    ]
    for record, expected in cases:
        _assert_read_refused({"records": [record]}, expected)


def test_stands_on_patch_authoring_refusals_preserve_memory(tmp_path: Path) -> None:
    world, code_base = dep_support.build_deferral_world(tmp_path)
    dep_id, _ = _seed_rich_dependent(world, code_base)
    mem_before = tree_bytes(world.memory)
    rec_inv = {"kind": "record", "id": BASE_INVARIANT}
    cases: list[tuple[str, dict[str, Any], str]] = [
        (
            "missing-base",
            _dep_confirm("DPD-MISSING", stands_on_patch={"keep_unchanged": True}),
            "no stored dependent record to patch",
        ),
        (
            "unmatched-remove-heading",
            _dep_confirm(dep_id, stands_on_patch={"keep_unchanged": True, "remove": [FILE_LINK]}),
            "matches no existing 'stands_on' link",
        ),
        (
            "unmatched-update-old",
            _dep_confirm(
                dep_id,
                stands_on_patch={
                    "keep_unchanged": True,
                    "update": [{"old": UNRELATED_LINK, "new": FILE_LINK}],
                },
            ),
            "matches no existing 'stands_on' link",
        ),
        (
            "dup-add-exact",
            _dep_confirm(
                dep_id,
                stands_on_patch={
                    "keep_unchanged": True,
                    "add": [{**FILE_LINK, "heading": "Landing"}],
                },
            ),
            "duplicate link target",
        ),
        (
            "dup-add-heading",
            _dep_confirm(
                dep_id,
                stands_on_patch={
                    "keep_unchanged": True,
                    "add": [{**FILE_LINK, "heading": "Other"}],
                },
            ),
            "duplicate link target",
        ),
        (
            "remove-update-conflict",
            _dep_confirm(
                dep_id,
                stands_on_patch={
                    "keep_unchanged": True,
                    "remove": [rec_inv],
                    "update": [{"old": rec_inv, "new": {**rec_inv, "heading": "H"}}],
                },
            ),
            "was already matched by",
        ),
        (
            "remove-all",
            _dep_confirm(dep_id, stands_on_patch={"keep_unchanged": True, "remove": _rich_links()}),
            "at least one link",
        ),
        (
            "blank-confirmed",
            _dep_confirm(dep_id, stands_on_patch={"keep_unchanged": True}, statement="   "),
            "confirmed.statement",
        ),
    ]
    for label, record, expected in cases:
        report = _write(
            world,
            {"records": [record], "history": [_changed_row(dep_id)]},
            **_dep_write_opts(code_base),
        )
        assert report.state == "refused", f"{label} should refuse"
        assert expected in report.render(), f"{label}: {report.render()}"
        assert tree_bytes(world.memory) == mem_before


# -- explicit keep parity tests -------------------------------------------------------------------


def test_keep_invariant_records_byte_identical_and_no_silent_inheritance(tmp_path: Path) -> None:
    world_keep, world_full, base = _paired_titled_worlds(tmp_path)
    all_kept = ["title", *SCOPE_KEYS, "supersedes", "admission"]
    new_stmt = "Code and memory always land together."
    full_fields = {k: base[k] for k in all_kept} | {"statement": new_stmt}
    res_keep = _write(world_keep, _inv_doc(_inv_rec({"statement": new_stmt}, all_kept)))
    res_full = _write(world_full, _inv_doc(_inv_rec(full_fields)))
    assert res_keep.state == "written", res_keep.render()
    assert res_full.state == "written", res_full.render()
    _assert_same_inv(world_keep, world_full)

    # On records[] with keep supplied, omitting required fields is refused (no silent inheritance).
    incomplete = _write(
        world_keep, _inv_doc(_inv_rec({"statement": "Incomplete."}, SCOPE_KEYS)), commit=False
    )
    assert incomplete.state == "refused" and "admission" in incomplete.render()


def test_keep_records_refuses_dropping_optional_base_fields_and_preserves_empty_supersedes(
    tmp_path: Path,
) -> None:
    world_a, world_b, base = _paired_titled_worlds(tmp_path)
    mem_before = tree_bytes(world_a.memory)
    assert base["title"] == "Landing pair" and base["supersedes"] == []

    # (a) Titled family updated via records[] with keep omitting 'title' is refused.
    fam_rec = _rec(
        "family",
        {"members": [BASE_INVARIANT]},
        record_id=BASE_FAMILY,
        keep=["guarantee", "routes", "admission"],
    )
    fam_drop = _write(
        world_a,
        {
            "records": [fam_rec],
            "history": [{**_changed_row(BASE_FAMILY), "examined": [BASE_INVARIANT]}],
        },
    )
    assert (
        fam_drop.state == "refused" and f"stored {BASE_FAMILY} carries 'title'" in fam_drop.render()
    )
    assert tree_bytes(world_a.memory) == mem_before

    # (b.1) Titled invariant updated via records[] with keep omitting 'title' is refused.
    drop_title = _inv_rec({"statement": "Drops title."}, [*SCOPE_KEYS, "admission"])
    inv_drop_title = _write(world_a, _inv_doc(drop_title))
    assert (
        inv_drop_title.state == "refused"
        and f"stored {BASE_INVARIANT} carries 'title'" in inv_drop_title.render()
    )
    assert tree_bytes(world_a.memory) == mem_before

    # (c) Invariant with empty supersedes: [] updated with keep omitting 'supersedes' succeeds.
    stmt = "Code and memory land together without listing empty supersedes."
    keep_no_sup = ["title", *SCOPE_KEYS, "admission"]
    full_fields = {k: base[k] for k in (*keep_no_sup, "supersedes")} | {"statement": stmt}
    res_omit = _write(world_a, _inv_doc(_inv_rec({"statement": stmt}, keep_no_sup)))
    res_full = _write(world_b, _inv_doc(_inv_rec(full_fields)))
    assert res_omit.state == "written" and res_full.state == "written"
    assert read_json(world_a.memory, BASE_INV_PATH)["supersedes"] == []
    _assert_same_inv(world_a, world_b)

    # (b.2) Invariant with non-empty supersedes updated with keep omitting 'supersedes' is refused.
    _commit_pinned(world_a.memory, "after empty supersedes test")
    old_ent = entry("E-OLD", target=[target("Helper.check")], scope=SCOPE, admission=ADMISSION)
    r_old = _write(world_a, {"entries": [old_ent]}, leaf="260928-MIK-L11")
    assert r_old.state == "written", r_old.render()
    sup_rec = _inv_rec({"supersedes": [r_old.records[0].id]}, ["statement", *keep_no_sup])
    assert _write(world_a, _inv_doc(sup_rec), leaf="260928-MIK-L12").state == "written"
    _commit_pinned(world_a.memory, "seeded non-empty supersedes")
    mem_sup = tree_bytes(world_a.memory)
    drop_sup = _inv_rec({"statement": "Drops supersedes."}, keep_no_sup)
    inv_drop_sup = _write(world_a, _inv_doc(drop_sup), leaf="260928-MIK-L13")
    assert (
        inv_drop_sup.state == "refused"
        and f"stored {BASE_INVARIANT} carries 'supersedes'" in inv_drop_sup.render()
    )
    assert tree_bytes(world_a.memory) == mem_sup


def test_keep_invariant_entries_byte_identical_for_scope_partial_scope_and_statement(
    tmp_path: Path,
) -> None:
    world_keep, world_full, base = _paired_titled_worlds(tmp_path)
    base_scope = {k: base[k] for k in SCOPE_KEYS}

    # 1. Keep all three scope fields while updating statement.
    stmt1 = "Code and memory land atomically."
    r1_keep = _write(
        world_keep,
        _ent_doc(entry("E-1", invariant_id=BASE_INVARIANT, statement=stmt1, keep=SCOPE_KEYS)),
    )
    r1_full = _write(
        world_full,
        _ent_doc(entry("E-1", invariant_id=BASE_INVARIANT, statement=stmt1, scope=base_scope)),
    )
    assert r1_keep.state == "written" and r1_full.state == "written"
    _assert_same_inv(world_keep, world_full)

    # 2. Keep statement + scope + admission while updating title only.
    _commit_pinned(world_keep.memory, "after 1")
    _commit_pinned(world_full.memory, "after 1")
    after_1 = read_json(world_keep.memory, BASE_INV_PATH)
    keep_entry = {
        "id": "E-2",
        "invariant_id": BASE_INVARIANT,
        "title": "Atomic landing pair",
        "keep": ["statement", *SCOPE_KEYS, "admission"],
    }
    full_entry = entry(
        "E-2",
        invariant_id=BASE_INVARIANT,
        title="Atomic landing pair",
        statement=after_1["statement"],
        scope=base_scope,
        admission=after_1["admission"],
    )
    r2_keep = _write(world_keep, {"entries": [keep_entry]}, leaf="260928-MIK-L100")
    r2_full = _write(world_full, {"entries": [full_entry]}, leaf="260928-MIK-L100")
    assert r2_keep.state == "written" and r2_full.state == "written"
    _assert_same_inv(world_keep, world_full)

    # 3. Partial scope update with omitted scope fields named in keep.
    _commit_pinned(world_keep.memory, "after 2")
    _commit_pinned(world_full.memory, "after 2")
    partial_entry = {
        "id": "E-3",
        "invariant_id": BASE_INVARIANT,
        "scope": {"applicability": "Every converted landing."},
        "keep": ["statement", "conditions", "exclusions"],
    }
    restated_entry = entry(
        "E-3",
        invariant_id=BASE_INVARIANT,
        statement=after_1["statement"],
        scope={**base_scope, "applicability": "Every converted landing."},
    )
    r3_keep = _write(world_keep, _ent_doc(partial_entry), leaf="260928-MIK-L101")
    r3_full = _write(world_full, _ent_doc(restated_entry), leaf="260928-MIK-L101")
    assert r3_keep.state == "written", r3_keep.render()
    assert r3_full.state == "written", r3_full.render()
    _assert_same_inv(world_keep, world_full)


def test_keep_family_records_byte_identical_to_full_restatement(tmp_path: Path) -> None:
    world_keep = build_world(tmp_path / "keep")
    world_full = _clone_world(world_keep, tmp_path / "full")
    base_fam = read_json(world_keep.memory, BASE_FAM_PATH)
    new_rule = entry("E-F1", target=[target("Helper.check")], scope=SCOPE, admission=ADMISSION)
    members = [BASE_INVARIANT, "handoff:E-F1"]
    row = {
        "subject": BASE_FAMILY,
        "disposition": "assigned",
        "reason": "Added Helper.check invariant.",
        "examined": members,
    }
    fam_keep = ["title", "guarantee", "routes", "admission"]
    full_fields = {k: base_fam[k] for k in fam_keep} | {"members": members}
    fam_rec_keep = _rec("family", {"members": members}, record_id=BASE_FAMILY, keep=fam_keep)
    fam_rec_full = _rec("family", full_fields, record_id=BASE_FAMILY)
    res_keep = _write(
        world_keep, {"entries": [new_rule], "records": [fam_rec_keep], "history": [row]}
    )
    res_full = _write(
        world_full, {"entries": [new_rule], "records": [fam_rec_full], "history": [row]}
    )
    assert res_keep.state == "written", res_keep.render()
    assert res_full.state == "written", res_full.render()
    id_keep = next(r.id for r in res_keep.records if r.handoff_entry == "E-F1")
    id_full = next(r.id for r in res_full.records if r.handoff_entry == "E-F1")
    assert (world_keep.memory / BASE_FAM_PATH).read_bytes() == (
        world_full.memory / BASE_FAM_PATH
    ).read_bytes().replace(id_full.encode(), id_keep.encode())


# -- explicit keep fail-closed refusals -----------------------------------------------------------


@pytest.mark.parametrize(
    "unkeepable",
    ["id", "kind", "revision", "status", "owner", "history", "schema", "origin", "writer"],
)
def test_keep_refuses_every_unkeepable_field_in_records_and_entries(unkeepable: str) -> None:
    keep_list = [unkeepable, *SCOPE_KEYS]
    rec = _rec("invariant", {"statement": "S."}, record_id=BASE_INVARIANT, keep=keep_list)
    _assert_read_refused({"records": [rec]}, f"field '{unkeepable}' is unkeepable")
    ent = entry("E-U", invariant_id=BASE_INVARIANT, statement="S.", keep=keep_list)
    _assert_read_refused({"entries": [ent]}, f"field '{unkeepable}' is unkeepable")


def _upd_e(eid: str, **kw: Any) -> dict[str, Any]:
    return entry(eid, invariant_id=BASE_INVARIANT, statement="S.", **kw)


def test_keep_and_scope_parse_time_fail_closed_refusals() -> None:
    stmt = {"statement": "S."}
    new_a = entry("E-A", scope=SCOPE, admission=ADMISSION)
    rec_cases: list[tuple[dict[str, Any], str]] = [
        (_dep_rec({"stands_on": []}) | {"keep": ["document"]}, "only on 'invariant' and 'family'"),
        (
            _inv_rec({"title": "T", **stmt}, SCOPE_KEYS, record_id=None, slug="new"),
            "'id' is required",
        ),
        (_inv_rec(stmt, []), "non-empty list"),
        (_inv_rec({}, "statement"), "non-empty list"),
        (_inv_rec({}, ["   "]), "non-empty field name"),
        (_inv_rec(stmt, ["applicability", *SCOPE_KEYS]), "duplicate field 'applicability'"),
        (_inv_rec(stmt, ["members", *SCOPE_KEYS]), "unknown or non-keepable field 'members'"),
        (
            _rec(
                "family", {"members": [BASE_INVARIANT]}, record_id=BASE_FAMILY, keep=["statement"]
            ),
            "unknown or non-keepable field 'statement'",
        ),
        (_inv_rec({**stmt, "keep": SCOPE_KEYS}), "move 'keep' beside 'fields'"),
        (_inv_rec(stmt, ["statement", *SCOPE_KEYS]), "cannot appear in both 'keep' and 'fields'"),
        (
            _inv_rec({"title": "No scope"}, ["statement", "supersedes", "admission"]),
            "[unfilled_curation_scope]",
        ),
        (_inv_rec({"applicability": "Only."}), "[unfilled_curation_scope]"),
    ]
    for rec, expected in rec_cases:
        _assert_read_refused({"records": [rec]}, expected)

    ent_cases: list[tuple[list[dict[str, Any]], str]] = [
        (
            [entry("E-N", scope=SCOPE, admission=ADMISSION, keep=["applicability"])],
            "'invariant_id' is required",
        ),
        ([{"id": "E-RULING", "keep": ["statement"]}], "'invariant_id' is required"),
        (
            [new_a, entry("E-B", invariant_id="handoff:E-A", statement="", keep=["statement"])],
            "'invariant_id' is required",
        ),
        (
            [_upd_e("E-C1", keep=["statement", *SCOPE_KEYS])],
            "in both 'keep' and explicit entry fields",
        ),
        (
            [_upd_e("E-C2", scope={"applicability": "X"}, keep=SCOPE_KEYS)],
            "in both 'keep' and explicit entry fields",
        ),
        ([_upd_e("E-P1", scope={"applicability": "Only."})], "[unfilled_curation_scope]"),
        (
            [_upd_e("E-P2", scope={"applicability": "Only."}, keep=["conditions"])],
            "[unfilled_curation_scope]",
        ),
    ]
    for entries_list, expected in ent_cases:
        _assert_read_refused({"entries": entries_list}, expected)


def test_keep_refuses_missing_base_record_and_absent_field_on_base(tmp_path: Path) -> None:
    world = build_world(tmp_path)
    mem_before = tree_bytes(world.memory)
    assert "title" not in read_json(world.memory, BASE_INV_PATH)
    keep_with_title = ["title", *SCOPE_KEYS, "supersedes", "admission"]
    keep_scope = [*SCOPE_KEYS, "supersedes", "admission"]
    row = [_changed_row(BASE_INVARIANT)]
    rec_t = _inv_rec({"statement": "S."}, keep_with_title)
    ent_t = _upd_e("E-T", keep=["title", *SCOPE_KEYS])
    rec_m = _inv_rec({"statement": "S."}, keep_scope, record_id="INV-MISSING")
    ent_m = entry("E-M", invariant_id="INV-MISSING", statement="S.", keep=SCOPE_KEYS)
    cases = [
        ("rec-title", {"records": [rec_t], "history": row}, "has no stored 'title' field"),
        ("ent-title", {"entries": [ent_t], "history": row}, "has no stored 'title' field"),
        ("rec-missing", {"records": [rec_m]}, "no stored invariant record INV-MISSING to keep"),
        ("ent-missing", {"entries": [ent_m]}, "no stored invariant INV-MISSING to keep"),
    ]
    for label, document, expected in cases:
        report = _write(world, document)
        assert report.state == "refused", f"{label} should refuse"
        assert expected in report.render(), f"{label}: {report.render()}"
        assert tree_bytes(world.memory) == mem_before


def test_malformed_shorthands_fail_fast_before_worklist_and_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = build_world(tmp_path)
    (world.contract.parent / WORKLIST_FILE_NAME).unlink(missing_ok=True)
    mem_before = tree_bytes(world.memory)

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("parse-refused shorthand must fail before worklist/index")

    monkeypatch.setattr(knowledge_write_route, "resolve_leaf_worklist", _forbid)
    monkeypatch.setattr(knowledge_write_route, "index_before_write", _forbid)

    bad_docs = (
        {"records": [_dep_rec({"stands_on_patch": {"keep_unchanged": False}})]},
        {"records": [_inv_rec({"statement": "S."}, ["status"])]},
    )
    for bad_doc in bad_docs:
        reply = _write_mcp(world, tmp_path, bad_doc)
        assert reply["state"] == "refused", reply
        assert tree_bytes(world.memory) == mem_before
