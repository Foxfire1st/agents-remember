"""Explicit ``keep`` validation and canonical field expansion for invariant and family updates.

Supports additive ``"keep": [...]`` on updates of existing ``invariant`` and ``family`` records in
both ``records[]`` and ``entries[]`` while keeping identity, lifecycle ``status``, writer-owned
fields, and semantic scope completeness strictly fail-closed.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from pydantic import ValidationError

from agents_remember.application.curator_scope import CuratorScope, read_curator_scope
from agents_remember.application.knowledge_writer.memory_state import deep_copy
from agents_remember.models.knowledge_files.assumptions import (
    AssumptionAssessment,
    AssumptionAttribution,
)
from agents_remember.models.knowledge_files.ids import RecordKind
from agents_remember.models.knowledge_files.records import schema_name

if TYPE_CHECKING:
    from agents_remember.application.knowledge_writer.authoring import Authoring
    from agents_remember.application.knowledge_writer.handoff import EntryRequest, RecordRequest

HANDLE_PREFIX: Final = "handoff:"
SCOPE_FIELDS: Final[frozenset[str]] = frozenset({"applicability", "conditions", "exclusions"})
KEEPABLE_FIELDS: Final[Mapping[str, frozenset[str]]] = {
    "invariant": frozenset(
        {
            "title",
            "statement",
            "applicability",
            "conditions",
            "exclusions",
            "supersedes",
            "admission",
        }
    ),
    "family": frozenset({"title", "guarantee", "members", "routes", "admission"}),
}
UNKEEPABLE_FIELDS: Final[frozenset[str]] = frozenset(
    {"id", "kind", "revision", "status", "owner", "history", "schema", "origin", "writer"}
)

Issue = tuple[str, str]
DetailedIssue = tuple[str, str, str | None, str | None, str | None]


@dataclass(frozen=True)
class RecordKeepInput:
    """Record header and fields handed to parse-time ``keep`` and scope validators."""

    raw: Mapping[str, Any]
    kind: RecordKind | None
    record_id: str | None
    fields: Mapping[str, Any]
    where: str


# -- parse-time checks ----------------------------------------------------------------------------


def _validate_keep_item(
    item: Any, allowed: frozenset[str], kind: str, seen: set[str]
) -> str | None:
    if not isinstance(item, str) or not item.strip():
        return "'keep' entries must be non-empty field name strings"
    if item != item.strip():
        return f"field name {item!r} in 'keep' must not carry surrounding whitespace"
    if item in seen:
        return f"duplicate field {item!r} in 'keep'"
    if item in UNKEEPABLE_FIELDS:
        return (
            f"field {item!r} is unkeepable and cannot appear in 'keep'; "
            "identity, lifecycle, and writer-owned fields stay explicit"
        )
    if item not in allowed:
        return f"unknown or non-keepable field {item!r} for {kind}; allowed: {sorted(allowed)}"
    return None


def _d(
    where: str, msg: str, fld: str | None = None, exp: str | None = None, obs: str | None = None
) -> DetailedIssue:
    return (where, msg, fld, exp, obs)


def _parse_keep_list(
    raw_keep: Any, kind: str, where: str
) -> tuple[tuple[str, ...], list[DetailedIssue]]:
    at = f"{where}.keep"
    if not isinstance(raw_keep, list) or not raw_keep:
        msg = (
            "'keep' must be a non-empty list of keepable field names; "
            "omit 'keep' when keeping nothing"
        )
        return (), [_d(at, msg, "keep", "list[str]", type(raw_keep).__name__)]
    allowed = KEEPABLE_FIELDS[kind]
    kept: list[str] = []
    seen: set[str] = set()
    issues: list[DetailedIssue] = []
    for pos, item in enumerate(raw_keep, start=1):
        err = _validate_keep_item(item, allowed, kind, seen)
        if err is not None:
            issues.append(_d(f"{at}[{pos}]", err, f"keep[{pos}]", "str", type(item).__name__))
        else:
            seen.add(item)
            kept.append(item)
    return tuple(kept), issues


def _record_keep_target_issues(spec: RecordKeepInput, at: str) -> list[DetailedIssue]:
    issues: list[DetailedIssue] = []
    if spec.record_id is None or spec.record_id.startswith(HANDLE_PREFIX):
        msg = "'keep' applies only to updates of an existing stored record ('id' is required)"
        issues.append(_d(at, msg, "keep"))
    if spec.raw.get("remove") is True:
        issues.append(_d(at, "'keep' cannot be combined with 'remove': true", "keep"))
    return issues


def read_record_keep(spec: RecordKeepInput) -> tuple[tuple[str, ...], list[DetailedIssue]]:
    """Read and validate top-level ``keep`` on a ``records[]`` item."""
    issues: list[DetailedIssue] = []
    if spec.kind in KEEPABLE_FIELDS and "keep" in spec.fields:
        msg = "move 'keep' beside 'fields' on the record object (not inside 'fields')"
        issues.append(_d(f"{spec.where}.fields.keep", msg, "fields.keep"))
    if "keep" not in spec.raw or spec.kind is None:
        return (), issues
    at = f"{spec.where}.keep"
    if spec.kind not in KEEPABLE_FIELDS:
        msg = f"'keep' is supported only on 'invariant' and 'family' records, not {spec.kind!r}"
        return (), [*issues, _d(at, msg, "keep")]
    issues.extend(_record_keep_target_issues(spec, at))
    kept, list_issues = _parse_keep_list(spec.raw["keep"], spec.kind, spec.where)
    issues.extend(list_issues)
    if overlap := sorted(set(kept) & set(spec.fields)):
        msg = (
            f"field(s) {overlap} cannot appear in both 'keep' and 'fields'; "
            "either keep the base value or supply a new one"
        )
        issues.append(_d(at, msg, "keep"))
    return kept, issues


def record_scope_problems(spec: RecordKeepInput, keep: Sequence[str]) -> list[DetailedIssue]:
    """Require complete semantic scope on new invariants, kept updates, and partial scope updates."""
    if spec.kind != "invariant":
        return []
    supplied_scope, kept_scope = set(spec.fields) & SCOPE_FIELDS, set(keep) & SCOPE_FIELDS
    if keep:
        if missing := sorted(SCOPE_FIELDS - (supplied_scope | kept_scope)):
            msg = (
                "[unfilled_curation_scope] author or explicitly list omitted scope field(s) "
                f"{missing} in 'keep' before recording the invariant"
            )
            return [_d(spec.where, msg, "fields")]
        return []
    if (spec.record_id is None or supplied_scope) and (
        missing := sorted(SCOPE_FIELDS - supplied_scope)
    ):
        msg = (
            "[unfilled_curation_scope] author applicability, conditions and exclusions "
            f"before recording the invariant (missing {missing})"
        )
        return [_d(spec.where, msg, "fields")]
    return []


def read_record_keep_and_scope(
    spec: RecordKeepInput,
) -> tuple[tuple[str, ...], list[DetailedIssue]]:
    """Run parse-time ``keep`` and scope completeness checks with structured field metadata."""

    keep, issues = read_record_keep(spec)
    issues.extend(record_scope_problems(spec, keep))
    return keep, issues


def _statement_explicitly_supplied(raw: Mapping[str, Any]) -> bool:
    stmt = raw.get("statement")
    if isinstance(stmt, str):
        return bool(stmt.strip())
    return stmt is not None


def _entry_keep_collisions(raw: Mapping[str, Any], kept: Sequence[str]) -> list[str]:
    supplied: set[str] = set()
    if _statement_explicitly_supplied(raw):
        supplied.add("statement")
    for key in ("title", "admission", "supersedes"):
        if raw.get(key) is not None:
            supplied.add(key)
    scope = raw.get("scope")
    if isinstance(scope, Mapping):
        supplied.update(key for key in SCOPE_FIELDS if key in scope)
    return sorted(set(kept) & supplied)


def read_entry_keep(
    raw: Mapping[str, Any], invariant_id: str | None, where: str
) -> tuple[tuple[str, ...], list[DetailedIssue]]:
    """Read and validate top-level ``keep`` on an ``entries[]`` item."""
    if "keep" not in raw:
        return (), []
    at, issues = f"{where}.keep", []
    if invariant_id is None or invariant_id.startswith(HANDLE_PREFIX):
        msg = "'keep' applies only to updates of an existing stored invariant ('invariant_id' is required)"
        issues.append(_d(at, msg, "keep"))
    kept, list_issues = _parse_keep_list(raw["keep"], "invariant", where)
    issues.extend(list_issues)
    if collisions := _entry_keep_collisions(raw, kept):
        msg = (
            f"field(s) {collisions} cannot appear in both 'keep' and explicit entry fields; "
            "either keep the base value or supply a new one"
        )
        issues.append(_d(at, msg, "keep"))
    return kept, issues


def _scope_refusal(
    where: str, message: str, *, exp: str | None = None, obs: str | None = None
) -> tuple[CuratorScope | None, dict[str, Any], list[DetailedIssue]]:
    return None, {}, [(where, f"[unfilled_curation_scope] {message}", "scope", exp, obs)]


def _read_partial_entry_scope(
    scope: Mapping[str, Any], kept_scope: set[str], where: str
) -> tuple[CuratorScope | None, dict[str, Any], list[DetailedIssue]]:
    if unknown := sorted(set(scope) - SCOPE_FIELDS):
        return _scope_refusal(
            where,
            f"unknown scope key(s) {unknown}; author applicability, conditions and exclusions",
        )
    if missing := sorted(SCOPE_FIELDS - (set(scope) | kept_scope)):
        return _scope_refusal(
            where,
            "author scope with applicability, conditions and exclusions or list omitted "
            f"scope field(s) {missing} in 'keep'",
        )
    if not scope:
        return None, {}, []
    probe = {
        "applicability": scope.get("applicability", "placeholder"),
        "conditions": scope.get("conditions", []),
        "exclusions": scope.get("exclusions", []),
    }
    read = read_curator_scope(probe)
    if isinstance(read, str):
        return _scope_refusal(where, read)
    return None, {key: getattr(read, key) for key in scope}, []


def _read_full_entry_scope(
    scope: Any, where: str
) -> tuple[CuratorScope | None, dict[str, Any], list[DetailedIssue]]:
    read = read_curator_scope(scope)
    if isinstance(read, str):
        obs = type(scope).__name__ if scope is not None and not isinstance(scope, Mapping) else None
        exp = "object" if obs is not None else None
        return _scope_refusal(where, read, exp=exp, obs=obs)
    return read, {}, []


def read_entry_scope(
    scope: Any, invariant_id: str | None, keep: Sequence[str], where: str
) -> tuple[CuratorScope | None, dict[str, Any], list[DetailedIssue]]:
    """Validate an entry's ``scope`` alongside any scope fields explicitly named in ``keep``."""

    kept_scope = set(keep) & SCOPE_FIELDS
    if invariant_id is None:
        return _read_full_entry_scope(scope, where)
    if scope is None:
        if missing := sorted(SCOPE_FIELDS - kept_scope) if kept_scope else []:
            return _scope_refusal(
                where,
                "author scope with applicability, conditions and exclusions or list omitted "
                f"scope field(s) {missing} in 'keep'",
            )
        return None, {}, []
    if not isinstance(scope, Mapping):
        return _scope_refusal(
            where,
            "author scope with applicability, conditions and exclusions before recording the entry",
            exp="object",
            obs=type(scope).__name__,
        )
    if not kept_scope:
        return _read_full_entry_scope(scope, where)
    return _read_partial_entry_scope(scope, kept_scope, where)


def read_entry_keep_and_scope_detailed(
    raw: Mapping[str, Any], entry: EntryRequest, where: str
) -> tuple[tuple[str, ...], CuratorScope | None, dict[str, Any], list[DetailedIssue]]:
    """Validate an entry's ``keep``, ``scope``, and ``statement`` with structured field metadata."""

    keep, issues = read_entry_keep(raw, entry.invariant_id, where)
    if entry.ruling:
        return keep, None, {}, issues
    scope, scope_updates, scope_issues = read_entry_scope(
        raw.get("scope"), entry.invariant_id, keep, where
    )
    issues.extend(scope_issues)
    if "statement" not in keep and not entry.statement.strip():
        obs = type(raw["statement"]).__name__ if "statement" in raw else None
        issues.append(
            (
                where,
                "an invariant's 'statement' is the producer's verbatim text",
                "statement",
                "str",
                obs,
            )
        )
    return keep, scope, scope_updates, issues


def read_entry_keep_and_scope(
    raw: Mapping[str, Any], entry: EntryRequest, where: str
) -> tuple[tuple[str, ...], CuratorScope | None, dict[str, Any], list[Issue]]:
    """Validate an entry's ``keep``, ``scope``, and ``statement`` requirements together."""

    keep, scope, upd, details = read_entry_keep_and_scope_detailed(raw, entry, where)
    return keep, scope, upd, [(w, m) for w, m, *_ in details]


# -- authoring expansion --------------------------------------------------------------------------


def _copy_kept_fields(
    operation: Authoring,
    document: dict[str, Any],
    before: Mapping[str, Any],
    keep: Sequence[str],
    at: str,
) -> bool:
    record_id = str(document["id"])
    ok = True
    for name in keep:
        if name not in before or before[name] is None:
            operation.problem(at, f"cannot keep {name!r}: {record_id} has no stored {name!r} field")
            ok = False
        else:
            document[name] = copy.deepcopy(before[name])
    return ok


def _account_for_base_fields(
    operation: Authoring,
    document: dict[str, Any],
    before: Mapping[str, Any],
    request: RecordRequest,
    fields: Mapping[str, Any],
) -> bool:
    """Refuse silently dropping stored keepable fields; preserve empty invariant ``supersedes``."""

    covered = set(request.keep) | set(fields)
    record_id = str(document["id"])
    at = f"record {request.key}.keep"
    ok = True
    for name in sorted(KEEPABLE_FIELDS.get(request.kind, ())):
        if name in covered or name not in before or before[name] is None:
            continue
        if request.kind == "invariant" and name == "supersedes" and before[name] == []:
            document["supersedes"] = []
            continue
        operation.problem(
            at,
            f"stored {record_id} carries '{name}'; either name '{name}' in 'keep' or "
            f"supply it in 'fields'",
        )
        ok = False
    return ok


_ASSUMPTION_APPEND_ONLY_FIELDS: Final[
    tuple[tuple[str, type[AssumptionAttribution] | type[AssumptionAssessment]], ...]
] = (
    ("attributions", AssumptionAttribution),
    ("assessments", AssumptionAssessment),
)


def _canonical_entry_key(entry: Mapping[str, Any]) -> str:
    return json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _normalize_append_only_list(
    operation: Authoring,
    raw: Any,
    model_cls: type[AssumptionAttribution] | type[AssumptionAssessment],
    where: str,
) -> list[dict[str, Any]] | None:
    if not isinstance(raw, list):
        operation.problem(where, "must be a list of objects")
        return None
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    ok = True
    for pos, item in enumerate(raw, start=1):
        try:
            doc = model_cls.model_validate(item).to_document()
        except ValidationError as exc:
            detail = "; ".join(
                f"{'.'.join(str(p) for p in err['loc']) or '-'}: {err['msg']}"
                for err in exc.errors()
            )
            operation.problem(f"{where}[{pos}]", detail)
            ok = False
            continue
        key = _canonical_entry_key(doc)
        if key not in seen:
            seen.add(key)
            normalized.append(doc)
    return normalized if ok else None


def _prior_append_only_entries(
    before: Mapping[str, Any] | None,
    field_name: str,
    model_cls: type[AssumptionAttribution] | type[AssumptionAssessment],
) -> list[dict[str, Any]]:
    raw = before.get(field_name) if before is not None else None
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        try:
            doc = model_cls.model_validate(item).to_document()
        except ValidationError:
            doc = dict(copy.deepcopy(item))
        key = _canonical_entry_key(doc)
        if key not in seen:
            seen.add(key)
            out.append(doc)
    return out


def _merge_assumption_append_only(
    operation: Authoring,
    request: RecordRequest,
    before: Mapping[str, Any] | None,
    fields: Mapping[str, Any],
    document: dict[str, Any],
) -> bool:
    """Enforce append-only preservation and exact-entry retry deduplication on AssumptionRecord."""

    record_id = str(document["id"])
    ok = True
    for field_name, model_cls in _ASSUMPTION_APPEND_ONLY_FIELDS:
        prior = _prior_append_only_entries(before, field_name, model_cls)
        if field_name not in fields:
            if prior:
                document[field_name] = copy.deepcopy(prior)
            else:
                document.pop(field_name, None)
            continue
        where = f"record {request.key}.{field_name}"
        incoming = _normalize_append_only_list(operation, fields[field_name], model_cls, where)
        if incoming is None:
            ok = False
            continue
        prior_keys = [_canonical_entry_key(entry) for entry in prior]
        incoming_keys = [_canonical_entry_key(entry) for entry in incoming]
        if len(incoming_keys) < len(prior_keys) or incoming_keys[: len(prior_keys)] != prior_keys:
            operation.problem(
                where,
                f"append-only '{field_name}' on {record_id} cannot delete, reorder, or mutate "
                "prior entries; preserve all prior entries verbatim as a prefix and append new entries",
            )
            ok = False
            continue
        if incoming:
            document[field_name] = incoming
        else:
            document.pop(field_name, None)
    return ok


def assemble_record_document(
    operation: Authoring,
    request: RecordRequest,
    record_id: str,
    before: Mapping[str, Any] | None,
    fields: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Assemble a ``records[]`` document from base, explicit ``fields``, and optional ``keep``."""

    if not request.keep:
        document: dict[str, Any] = (
            deep_copy(before)
            if before is not None
            else {"schema": schema_name(request.kind), "id": record_id}
        )
        document.update(fields)
        if request.kind == "assumption" and not _merge_assumption_append_only(
            operation, request, before, fields, document
        ):
            return None
        return document
    at = f"record {request.key}.keep"
    if before is None:
        operation.problem(at, f"no stored {request.kind} record {record_id} to keep fields from")
        return None
    if before.get("status") == "retired" and "status" not in fields:
        operation.problem(
            at,
            f"cannot use 'keep' on retired record {record_id} without explicit 'status' in "
            "'fields' (status is unkeepable)",
        )
        return None
    document = {"schema": schema_name(request.kind), "id": record_id}
    ok_kept = _copy_kept_fields(operation, document, before, request.keep, at)
    ok_base = _account_for_base_fields(operation, document, before, request, fields)
    if not (ok_kept and ok_base):
        return None
    document.update(fields)
    return document


def _apply_entry_scope(document: dict[str, Any], entry: EntryRequest) -> None:
    if entry.scope is not None:
        document["applicability"] = entry.scope.applicability
        document["conditions"] = list(entry.scope.conditions)
        document["exclusions"] = list(entry.scope.exclusions)
        return
    for key, value in entry.scope_updates.items():
        document[key] = list(value) if key in ("conditions", "exclusions") else value


def _apply_entry_keep(
    operation: Authoring,
    document: dict[str, Any],
    entry: EntryRequest,
    invariant_id: str,
    before: Mapping[str, Any] | None,
) -> bool:
    if not entry.keep:
        return True
    at = f"entry {entry.entry_id}.keep"
    if before is None:
        operation.problem(at, f"no stored invariant {invariant_id} to keep fields from")
        return False
    return _copy_kept_fields(operation, document, before, entry.keep, at)


def _apply_optional_entry_fields(document: dict[str, Any], entry: EntryRequest) -> None:
    for key, value in (
        ("title", entry.title),
        ("admission", entry.admission),
        ("status", entry.status),
    ):
        if value is not None:
            document[key] = value


def apply_entry_fields(
    operation: Authoring,
    document: dict[str, Any],
    entry: EntryRequest,
    invariant_id: str,
    before: Mapping[str, Any] | None,
) -> bool:
    """Apply an entry's explicit fields and any ``keep`` fields onto ``document``."""

    if not _apply_entry_keep(operation, document, entry, invariant_id, before):
        return False
    if "statement" not in entry.keep:
        document["statement"] = entry.statement
    _apply_optional_entry_fields(document, entry)
    _apply_entry_scope(document, entry)
    if entry.supersedes:
        resolved = [
            operation.resolve_id(one, f"entry {entry.entry_id}") for one in entry.supersedes
        ]
        document["supersedes"] = list(dict.fromkeys(one for one in resolved if one))
    return True
