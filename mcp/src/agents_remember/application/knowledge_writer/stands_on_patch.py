"""Dependent ``stands_on_patch`` validation and live tip re-capture expansion.

Expands an existing dependent record's ``fields.stands_on_patch`` (``keep_unchanged: true``,
optional ``add`` / ``remove`` / ``update``) into clean target descriptors carrying no carried
``blob``, ``content``, or ``revision`` so the writer's confirmation path re-captures every kept,
added, and updated target live at the code candidate.

Expansion uses a two-step rerun contract:

1. Strict expansion against the current candidate dependent's ``stands_on`` handles first writes,
   sequential sibling handoffs, leaf-created dependents, and crossings.
2. When strict expansion fails and a distinct base dependent exists, every operation is validated
   strictly against the base dependent (rejecting typos and base collisions fail-closed) and then
   applied idempotently onto the current candidate (no-op for already-applied removes, updates, and
   adds; fail-closed when an update has neither old nor new link present in the candidate).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from agents_remember.application.knowledge_writer.authoring import Authoring

STANDS_ON_PATCH_KEYS: Final[frozenset[str]] = frozenset(
    {"keep_unchanged", "add", "remove", "update"}
)
_PATCH_UPDATE_KEYS: Final[frozenset[str]] = frozenset({"old", "new"})
_FILE_TARGET_KEYS: Final[frozenset[str]] = frozenset({"kind", "path", "heading", "blob"})
_ANCHOR_TARGET_KEYS: Final[frozenset[str]] = frozenset({"kind", "anchor", "heading"})
_ANCHOR_INNER_KEYS: Final[frozenset[str]] = frozenset({"path", "locator", "blob", "content"})
_RECORD_TARGET_KEYS: Final[frozenset[str]] = frozenset({"kind", "id", "heading", "revision"})
FILE_TARGET_KEYS: Final[frozenset[str]] = _FILE_TARGET_KEYS
ANCHOR_TARGET_KEYS: Final[frozenset[str]] = _ANCHOR_TARGET_KEYS
ANCHOR_INNER_KEYS: Final[frozenset[str]] = _ANCHOR_INNER_KEYS
RECORD_TARGET_KEYS: Final[frozenset[str]] = _RECORD_TARGET_KEYS

Issue = tuple[str, str]
LocatorReader = Callable[[Any], Any]
ProblemSink = Callable[[str, str], None]


@dataclass(frozen=True)
class StandsOnPatchRequest:
    """Inputs for expanding ``stands_on_patch`` onto a dependent document."""

    document: dict[str, Any]
    before: Mapping[str, Any] | None
    patch: Any
    where: str
    base_before: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class PatchTarget:
    """One normalized dependent link descriptor and its canonical matching/collision keys."""

    descriptor: dict[str, Any]
    exact_key: tuple[Any, ...]
    target_key: tuple[Any, ...]
    label: str


@dataclass(frozen=True)
class _BatchOptions:
    """Shared context for one ``_PatchBatch`` expansion pass."""

    at: str
    locator_reader: LocatorReader
    report_problem: ProblemSink
    idempotent: bool = False


@dataclass
class _PatchBatch:
    """Working state while expanding one ``stands_on_patch`` against a stored dependent."""

    base_targets: list[PatchTarget]
    indices_by_exact: dict[tuple[Any, ...], list[int]]
    options: _BatchOptions
    claimed_by: dict[int, str] = field(default_factory=dict)
    removed: set[int] = field(default_factory=set)
    updates_by_index: dict[int, PatchTarget] = field(default_factory=dict)
    ordered_new: list[tuple[PatchTarget, str]] = field(default_factory=list)
    seen_targets: dict[tuple[Any, ...], str] = field(default_factory=dict)
    added: list[PatchTarget] = field(default_factory=list)
    ok: bool = True

    @classmethod
    def from_targets(cls, base_targets: list[PatchTarget], options: _BatchOptions) -> _PatchBatch:
        """Index parsed target descriptors by exact matching key for one expansion pass."""

        indices: dict[tuple[Any, ...], list[int]] = {}
        for idx, target in enumerate(base_targets):
            indices.setdefault(target.exact_key, []).append(idx)
        return cls(base_targets, indices, options)

    def _fail(self, where: str, message: str) -> None:
        self.options.report_problem(where, message)
        self.ok = False

    def _parse(self, raw: Any, where: str, fallback: str) -> PatchTarget | None:
        target, err = parse_patch_target(raw, self.options.locator_reader)
        if err is not None or target is None:
            self._fail(where, err or fallback)
            return None
        return target

    def _claim_exact(self, target: PatchTarget, slot_label: str, where: str) -> int | None:
        """Claim a unique matching base index, returning ``None`` if absent or ``-1`` on error."""

        matches = self.indices_by_exact.get(target.exact_key, [])
        if not matches:
            return None
        if len(matches) > 1:
            self._fail(
                where,
                f"{slot_label} target {target.label} matches {len(matches)} existing 'stands_on' "
                "links ambiguously",
            )
            return -1
        idx = matches[0]
        if idx in self.claimed_by:
            self._fail(
                where, f"target {target.label} was already matched by {self.claimed_by[idx]}"
            )
            return -1
        self.claimed_by[idx] = slot_label
        return idx

    def _report_missing(self, where: str, slot_label: str, target: PatchTarget) -> None:
        self._fail(
            where, f"{slot_label} target {target.label} matches no existing 'stands_on' link"
        )

    def _is_claimed_unique(self, target: PatchTarget) -> bool:
        matches = self.indices_by_exact.get(target.exact_key, [])
        return len(matches) == 1 and matches[0] in self.claimed_by

    def _has_unclaimed_exact(self, target: PatchTarget) -> bool:
        matches = self.indices_by_exact.get(target.exact_key, [])
        return len(matches) == 1 and matches[0] not in self.claimed_by

    def _parse_update_item(self, pos: int, raw_item: Any) -> tuple[PatchTarget, PatchTarget] | None:
        item_at = f"{self.options.at}.update[{pos}]"
        if not isinstance(raw_item, Mapping):
            self._fail(item_at, "each 'update' item must be a JSON object {old, new}")
            return None
        if unknown := sorted(set(raw_item) - _PATCH_UPDATE_KEYS):
            self._fail(item_at, f"unknown update key(s) {unknown}; allowed: ['new', 'old']")
            return None
        old_t = self._parse(
            raw_item.get("old"), f"{item_at}.old", "an update item requires 'old' naming the target"
        )
        new_t = self._parse(
            raw_item.get("new"), f"{item_at}.new", "an update item requires 'new' naming the target"
        )
        return None if old_t is None or new_t is None else (old_t, new_t)

    def apply_removes(self, raw_removes: Sequence[Any]) -> None:
        """Apply ``remove`` targets strictly, or as no-ops when already dropped in rerun mode."""
        for pos, raw_item in enumerate(raw_removes, start=1):
            item_at = f"{self.options.at}.remove[{pos}]"
            target = self._parse(raw_item, item_at, "invalid remove target")
            if target is None or (self.options.idempotent and self._is_claimed_unique(target)):
                continue
            idx = self._claim_exact(target, f"remove[{pos}]", item_at)
            if idx is None and not self.options.idempotent:
                self._report_missing(item_at, f"remove[{pos}]", target)
            elif idx is not None and idx >= 0:
                self.removed.add(idx)

    def _apply_parsed_update(self, pos: int, old_t: PatchTarget, new_t: PatchTarget) -> None:
        """Replace ``old_t`` with ``new_t``, or confirm ``new_t`` is already present in rerun mode."""

        item_at = f"{self.options.at}.update[{pos}]"
        idx = self._claim_exact(old_t, f"update[{pos}].old", f"{item_at}.old")
        if idx is not None:
            if idx >= 0:
                self.updates_by_index[idx] = new_t
                self.ordered_new.append((new_t, f"{item_at}.new"))
            return
        if not self.options.idempotent:
            self._report_missing(f"{item_at}.old", f"update[{pos}].old", old_t)
        elif self._claim_exact(new_t, f"update[{pos}].new", f"{item_at}.new") is None:
            self._fail(
                item_at,
                f"update[{pos}] target {old_t.label} -> {new_t.label} cannot be applied "
                "idempotently: neither old nor new link is present in the current 'stands_on'",
            )

    def apply_updates(self, raw_updates: Sequence[Any]) -> None:
        for pos, raw_item in enumerate(raw_updates, start=1):
            parsed = self._parse_update_item(pos, raw_item)
            if parsed is not None:
                self._apply_parsed_update(pos, parsed[0], parsed[1])

    def apply_idempotent_updates(self, raw_updates: Sequence[Any], raw_adds: Sequence[Any]) -> None:
        """Apply updates sink-first in rerun mode so target-reusing chains preserve applied state."""

        parsed_updates = [
            (pos, parsed[0], parsed[1])
            for pos, raw_item in enumerate(raw_updates, start=1)
            if (parsed := self._parse_update_item(pos, raw_item)) is not None
        ]
        add_keys = _valid_target_keys(raw_adds, self.options.locator_reader)
        by_new = {new_t.exact_key: old_t.exact_key for _, old_t, new_t in parsed_updates}
        present_keys = set(self.indices_by_exact)
        for pos, old_t, new_t in _order_updates_sink_first(parsed_updates):
            if self._has_unclaimed_exact(new_t) and _old_produced_by_applied_op(
                old_t.exact_key, by_new, add_keys, present_keys
            ):
                self._claim_exact(
                    new_t, f"update[{pos}].new", f"{self.options.at}.update[{pos}].new"
                )
                continue
            self._apply_parsed_update(pos, old_t, new_t)

    def register_unique(self) -> None:
        """Register every kept and updated target key to detect collisions before appends."""

        for idx, base_t in enumerate(self.base_targets):
            if idx not in self.removed and idx not in self.updates_by_index:
                self._claim_target(base_t, f"kept link #{idx + 1}", self.options.at)
        for new_t, new_at in self.ordered_new:
            self._claim_target(new_t, new_at, new_at)

    def _already_present(self, target: PatchTarget) -> bool:
        return any(
            idx not in self.removed and idx not in self.updates_by_index
            for idx in self.indices_by_exact.get(target.exact_key, ())
        )

    def collect_adds(self, raw_adds: Sequence[Any]) -> None:
        """Append new targets, treating exact matches as idempotent no-ops in rerun mode."""

        for pos, raw_item in enumerate(raw_adds, start=1):
            item_at = f"{self.options.at}.add[{pos}]"
            target = self._parse(raw_item, item_at, "invalid add target")
            if target is None or (self.options.idempotent and self._already_present(target)):
                continue
            if self._claim_target(target, item_at, item_at):
                self.added.append(target)

    def _claim_target(self, target: PatchTarget, label: str, where: str) -> bool:
        if target.target_key in self.seen_targets:
            self._fail(
                where,
                f"duplicate link target {target.label} collides with "
                f"{self.seen_targets[target.target_key]}",
            )
            return False
        self.seen_targets[target.target_key] = label
        return True

    def descriptors(self) -> list[dict[str, Any]]:
        """Render clean target descriptors stripped of recorded blobs, content, and revisions."""

        result = [
            self.updates_by_index[idx].descriptor
            if idx in self.updates_by_index
            else base_t.descriptor
            for idx, base_t in enumerate(self.base_targets)
            if idx not in self.removed
        ]
        result.extend(item.descriptor for item in self.added)
        return result


_ParsedUpdate = tuple[int, PatchTarget, PatchTarget]


def _valid_target_keys(
    raw_items: Sequence[Any], locator_reader: LocatorReader
) -> frozenset[tuple[Any, ...]]:
    keys: set[tuple[Any, ...]] = set()
    for raw_item in raw_items:
        target, err = parse_patch_target(raw_item, locator_reader)
        if err is None and target is not None:
            keys.add(target.exact_key)
    return frozenset(keys)


def _order_updates_sink_first(updates: Sequence[_ParsedUpdate]) -> list[_ParsedUpdate]:
    by_old = {item[1].exact_key: item for item in updates}
    ordered: list[_ParsedUpdate] = []
    visited: set[tuple[Any, ...]] = set()

    def visit(item: _ParsedUpdate) -> None:
        key = item[1].exact_key
        if key in visited:
            return
        visited.add(key)
        if (downstream := by_old.get(item[2].exact_key)) is not None:
            visit(downstream)
        ordered.append(item)

    for item in updates:
        visit(item)
    return ordered


def _old_produced_by_applied_op(
    old_key: tuple[Any, ...],
    by_new: Mapping[tuple[Any, ...], tuple[Any, ...]],
    add_keys: frozenset[tuple[Any, ...]],
    present_keys: set[tuple[Any, ...]],
) -> bool:
    cursor = old_key
    seen: set[tuple[Any, ...]] = set()
    while cursor not in seen:
        seen.add(cursor)
        if cursor in add_keys:
            return True
        upstream = by_new.get(cursor)
        if upstream is None:
            return False
        if upstream not in present_keys:
            return True
        cursor = upstream
    return False


def _read_patch_list(patch: Mapping[str, Any], key: str, batch: _PatchBatch) -> Sequence[Any]:
    if key not in patch:
        return ()
    raw = patch[key]
    if not isinstance(raw, list):
        msg = (
            "'update' must be a list of {old, new} target objects"
            if key == "update"
            else f"'{key}' must be a list of dependent link targets"
        )
        batch._fail(f"{batch.options.at}.{key}", msg)
        return ()
    return raw


def _run_batch(
    targets: list[PatchTarget], patch: Mapping[str, Any], options: _BatchOptions
) -> list[dict[str, Any]] | None:
    """Execute one full remove -> update -> uniqueness -> add pass over ``targets``."""

    batch = _PatchBatch.from_targets(targets, options)
    raw_removes = _read_patch_list(patch, "remove", batch)
    raw_updates = _read_patch_list(patch, "update", batch)
    raw_adds = _read_patch_list(patch, "add", batch)
    if options.idempotent:
        batch.apply_idempotent_updates(raw_updates, raw_adds)
        batch.apply_removes(raw_removes)
    else:
        batch.apply_removes(raw_removes)
        batch.apply_updates(raw_updates)
    batch.register_unique()
    batch.collect_adds(raw_adds)
    return batch.descriptors() if batch.ok else None


# -- target descriptor parsing --------------------------------------------------------------------


def _nonblank(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _with_heading(descriptor: dict[str, Any], heading: str | None) -> dict[str, Any]:
    return {**descriptor, "heading": heading} if heading is not None else descriptor


def _format_label(base: str, heading: str | None) -> str:
    return f"{base} (heading={heading!r})" if heading is not None else base


def _read_optional_heading(raw: Mapping[str, Any]) -> tuple[str | None, str | None]:
    if "heading" not in raw:
        return None, None
    heading = _nonblank(raw["heading"])
    if heading is None:
        return None, "'heading' must be a non-empty string when supplied (omit it when absent)"
    return heading, None


def _parse_file_target(
    raw: Mapping[str, Any], heading: str | None
) -> tuple[PatchTarget | None, str | None]:
    """Normalize a ``file`` dependent link descriptor, stripping any recorded ``blob``."""
    if unknown := sorted(set(raw) - _FILE_TARGET_KEYS):
        return None, f"unknown file link key(s) {unknown}"
    path = _nonblank(raw.get("path"))
    if path is None:
        return None, "a file link names its repository-relative 'path'"
    desc = _with_heading({"kind": "file", "path": path}, heading)
    label = _format_label(f"file:{path}", heading)
    return PatchTarget(desc, ("file", path, heading), ("file", path), label), None


def _parse_anchor_target(
    raw: Mapping[str, Any], heading: str | None, locator_reader: LocatorReader
) -> tuple[PatchTarget | None, str | None]:
    """Normalize an ``anchor`` dependent link descriptor, stripping recorded blob and content."""
    if unknown := sorted(set(raw) - _ANCHOR_TARGET_KEYS):
        return None, f"unknown anchor link key(s) {unknown}"
    anchor = raw.get("anchor")
    if not isinstance(anchor, Mapping):
        return None, "an anchor link is {kind: anchor, anchor: {path, locator}, heading?}"
    if unknown_inner := sorted(set(anchor) - _ANCHOR_INNER_KEYS):
        return None, f"unknown anchor key(s) {unknown_inner}"
    path = _nonblank(anchor.get("path"))
    if path is None:
        return None, "an anchor link names its repository-relative 'anchor.path'"
    locator = locator_reader(anchor.get("locator"))
    if isinstance(locator, str):
        return None, locator
    loc_doc = dict(locator.document)
    loc_key = json.dumps(loc_doc, sort_keys=True, separators=(",", ":"))
    desc = _with_heading({"kind": "anchor", "anchor": {"path": path, "locator": loc_doc}}, heading)
    label = _format_label(f"anchor:{path}@{locator.describe()}", heading)
    return PatchTarget(
        desc, ("anchor", path, loc_key, heading), ("anchor", path, loc_key), label
    ), None


def _parse_record_target(
    raw: Mapping[str, Any], heading: str | None
) -> tuple[PatchTarget | None, str | None]:
    """Normalize a ``record`` dependent link descriptor, stripping any recorded ``revision``."""
    if unknown := sorted(set(raw) - _RECORD_TARGET_KEYS):
        return None, f"unknown record link key(s) {unknown}"
    record_id = _nonblank(raw.get("id"))
    if record_id is None:
        return None, "a record link names the target record 'id'"
    desc = _with_heading({"kind": "record", "id": record_id}, heading)
    label = _format_label(f"record:{record_id}", heading)
    return PatchTarget(desc, ("record", record_id, heading), ("record", record_id), label), None


def parse_patch_target(
    raw: Any, locator_reader: LocatorReader
) -> tuple[PatchTarget | None, str | None]:
    """Parse one dependent link target descriptor, stripping recorded blobs/content/revisions."""
    if not isinstance(raw, Mapping):
        return (
            None,
            "a target link is {kind: file, path} | {kind: anchor, anchor: {path, locator}} | "
            "{kind: record, id}",
        )
    heading, heading_err = _read_optional_heading(raw)
    if heading_err is not None:
        return None, heading_err
    kind = raw.get("kind")
    if kind == "file":
        return _parse_file_target(raw, heading)
    if kind == "anchor":
        return _parse_anchor_target(raw, heading, locator_reader)
    if kind == "record":
        return _parse_record_target(raw, heading)
    return None, f"unknown link kind {kind!r}; allowed: 'anchor', 'file', 'record'"


def _parse_base_links(
    raw_base: Any, at: str, locator_reader: LocatorReader, report_problem: ProblemSink
) -> list[PatchTarget] | None:
    """Parse every existing link from a stored dependent's ``stands_on`` list."""
    if not isinstance(raw_base, list):
        report_problem(at, "stored dependent has no valid 'stands_on' list to patch")
        return None
    parsed: list[PatchTarget] = []
    for pos, raw_link in enumerate(raw_base, start=1):
        target, err = parse_patch_target(raw_link, locator_reader)
        if err is not None or target is None:
            report_problem(at, f"stored stands_on[{pos}] cannot be patched: {err}")
            return None
        parsed.append(target)
    return parsed


# -- parse-time checks ----------------------------------------------------------------------------


DetailedIssue = tuple[str, str, str | None, str | None, str | None]
_FieldErr = tuple[str, str, str | None, str | None]


def _e(fld: str, msg: str, exp: str | None = None, obs: str | None = None) -> _FieldErr:
    return (fld, msg, exp, obs)


def _patch_target_list_problems(
    raw_list: Any, fld: str, key: str, locator_reader: LocatorReader
) -> list[_FieldErr]:
    if not isinstance(raw_list, list):
        msg = f"'{key}' must be a list of dependent link targets"
        return [_e(fld, msg, "list", type(raw_list).__name__)]
    return [
        _e(f"{fld}[{pos}]", err)
        for pos, item in enumerate(raw_list, start=1)
        if (err := parse_patch_target(item, locator_reader)[1]) is not None
    ]


def _patch_one_update_problems(
    item: Any, fld: str, locator_reader: LocatorReader
) -> list[_FieldErr]:
    if not isinstance(item, Mapping):
        msg = "each 'update' item must be a JSON object {old, new}"
        return [_e(fld, msg, "object", type(item).__name__)]
    issues: list[_FieldErr] = []
    if unknown := sorted(set(item) - _PATCH_UPDATE_KEYS):
        issues.append(_e(fld, f"unknown update key(s) {unknown}; allowed: ['new', 'old']"))
    for side in ("old", "new"):
        if side not in item:
            issues.append(
                _e(f"{fld}.{side}", f"an update item requires '{side}' naming the target")
            )
        elif (err := parse_patch_target(item[side], locator_reader)[1]) is not None:
            issues.append(_e(f"{fld}.{side}", err))
    return issues


def _patch_body_problems(patch: Any, fld: str, locator_reader: LocatorReader) -> list[_FieldErr]:
    if not isinstance(patch, Mapping):
        msg = (
            "'stands_on_patch' must be a JSON object {keep_unchanged: true, add?, remove?, update?}"
        )
        return [_e(fld, msg, "object", type(patch).__name__)]
    issues: list[_FieldErr] = []
    if u := sorted(set(patch) - STANDS_ON_PATCH_KEYS):
        msg = f"unknown stands_on_patch key(s) {u}; allowed: {sorted(STANDS_ON_PATCH_KEYS)}"
        issues.append(_e(fld, msg))
    if patch.get("keep_unchanged") is not True:
        obs = type(patch["keep_unchanged"]).__name__ if "keep_unchanged" in patch else None
        msg = "'keep_unchanged' must be explicitly true; use full 'stands_on' to replace all links"
        issues.append(_e(f"{fld}.keep_unchanged", msg, "bool", obs))
    for key in ("add", "remove"):
        if key in patch:
            issues.extend(
                _patch_target_list_problems(patch[key], f"{fld}.{key}", key, locator_reader)
            )
    if "update" in patch:
        upd = patch["update"]
        if not isinstance(upd, list):
            msg = "'update' must be a list of {old, new} target objects"
            issues.append(_e(f"{fld}.update", msg, "list", type(upd).__name__))
        else:
            for pos, item in enumerate(upd, 1):
                issues.extend(
                    _patch_one_update_problems(item, f"{fld}.update[{pos}]", locator_reader)
                )
    return issues


def stands_on_patch_problems(
    raw: Mapping[str, Any],
    kind: str | None,
    record_id: str | None,
    where: str,
    locator_reader: LocatorReader,
) -> list[DetailedIssue]:
    fields = raw.get("fields")
    if not isinstance(fields, Mapping) or "stands_on_patch" not in fields or kind is None:
        return []
    fld = "fields.stands_on_patch"
    if kind != "dependent":
        msg = f"'stands_on_patch' applies only to 'dependent' records, not {kind!r}"
        return [(f"{where}.{fld}", msg, fld, None, None)]
    issues: list[_FieldErr] = []
    if record_id is None:
        msg = (
            "'stands_on_patch' updates an existing dependent record ('id' is required); "
            "use full 'stands_on' for a new dependent"
        )
        issues.append(_e(fld, msg))
    if raw.get("remove") is True:
        issues.append(_e(fld, "'stands_on_patch' cannot be combined with 'remove': true"))
    if "stands_on" in fields:
        msg = "supply either 'stands_on' or 'stands_on_patch' on a dependent, never both"
        issues.append(_e(fld, msg))
    issues.extend(_patch_body_problems(fields["stands_on_patch"], fld, locator_reader))
    return [(f"{where}.{f}", m, f, e, o) for f, m, e, o in issues]


# -- authoring expansion --------------------------------------------------------------------------


def _collector() -> tuple[list[Issue], ProblemSink]:
    issues: list[Issue] = []

    def report(where: str, message: str) -> None:
        issues.append((where, message))

    return issues, report


def _expand_idempotent_fallback(
    cur_targets: list[PatchTarget],
    request: StandsOnPatchRequest,
    at: str,
    locator_reader: LocatorReader,
) -> tuple[list[dict[str, Any]] | None, list[Issue] | None]:
    """Validate ``patch`` strictly against base ``B``, then apply idempotently onto candidate."""
    if request.base_before is None:
        return None, None
    base_issues, base_sink = _collector()
    base_targets = _parse_base_links(
        request.base_before.get("stands_on"), at, locator_reader, base_sink
    )
    if base_targets is None:
        return None, None
    if [t.exact_key for t in cur_targets] == [t.exact_key for t in base_targets]:
        return None, None
    base_opts = _BatchOptions(at, locator_reader, base_sink)
    if _run_batch(base_targets, request.patch, base_opts) is None:
        return None, base_issues
    idemp_issues, idemp_sink = _collector()
    idemp_opts = _BatchOptions(at, locator_reader, idemp_sink, idempotent=True)
    return _run_batch(cur_targets, request.patch, idemp_opts), idemp_issues


def expand_stands_on_patch(
    operation: Authoring, request: StandsOnPatchRequest, locator_reader: LocatorReader
) -> bool:
    """Expand ``stands_on_patch`` into clean target descriptors before live link capture."""
    request.document.pop("stands_on_patch", None)
    at = f"{request.where}.stands_on_patch"
    if request.before is None:
        operation.problem(
            at, "no stored dependent record to patch; use full 'stands_on' for a new dependent"
        )
        return False
    patch = request.patch
    if not isinstance(patch, Mapping) or patch.get("keep_unchanged") is not True:
        operation.problem(at, "'stands_on_patch' must be a JSON object with 'keep_unchanged': true")
        return False
    cur_targets = _parse_base_links(
        request.before.get("stands_on"), at, locator_reader, operation.problem
    )
    if cur_targets is None:
        return False
    step1_issues, step1_sink = _collector()
    descriptors = _run_batch(cur_targets, patch, _BatchOptions(at, locator_reader, step1_sink))
    if descriptors is not None:
        request.document["stands_on"] = descriptors
        return True
    fallback, step2_issues = _expand_idempotent_fallback(cur_targets, request, at, locator_reader)
    if fallback is not None:
        request.document["stands_on"] = fallback
        return True
    for where, message in step2_issues if step2_issues else step1_issues:
        operation.problem(where, message)
    return False
