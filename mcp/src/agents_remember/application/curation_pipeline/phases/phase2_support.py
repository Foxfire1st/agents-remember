"""Deterministic helpers for Phase 2: emitted-row registration, quoting and hunk packing."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..assembler import HandoffDraft, NamespaceCallRequest, namespace_call_entries
from ..config import FAMILY_KEEPABLE_FIELDS, INVARIANT_KEEPABLE_FIELDS, HarnessAbort, StopReason
from ..provenance import ProvenanceItem, ProvenanceLedger

_WHITESPACE = re.compile(r"\s+")
_PROOF_CRITICAL_RE = re.compile(
    r"(\bassert\b|\bexpect\s*\(|\braises\b|\bshould\b|\btoBe\b|==|"
    r"\bdef\s+test_|\b(?:it|test|describe)\s*\(|\bparametrize\b)",
    re.IGNORECASE,
)
_PROOF_ASSERTION_RE = re.compile(
    r"(\bassert\b|\bexpect\s*\(|\braises\b|\bshould\b|\btoBe\b|==)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class CallOrigin:
    """Provenance metadata for one model call that emitted handoff rows."""

    call_id: str
    phase: str
    prompt_sha256: str
    reasoning: str
    namespace_prefix: str | None = None
    parent_call_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EmittedBatch:
    """One model call's emitted handoff entries, records, and history rows."""

    entries: list[dict[str, Any]] = field(default_factory=list)
    records: list[dict[str, Any]] = field(default_factory=list)
    history_rows: list[dict[str, Any]] = field(default_factory=list)


def register_emitted(
    draft: HandoffDraft,
    provenance: ProvenanceLedger,
    batch: EmittedBatch,
    origin: CallOrigin,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """Add one call's emitted rows to the draft and record their provenance."""

    existing = {str(entry.get("id") or "") for entry in draft.entries if entry.get("id")}
    namespaced, rewritten_records, rewritten_history, id_map = namespace_call_entries(
        NamespaceCallRequest(
            entries=batch.entries,
            records=batch.records,
            history_rows=batch.history_rows,
            call_id=origin.call_id,
            existing_entry_ids=existing,
            namespace_prefix=origin.namespace_prefix,
        )
    )
    _record_entries(draft, provenance, namespaced, origin)
    _record_records(draft, provenance, rewritten_records, origin)
    _record_history(draft, provenance, rewritten_history, origin)
    return namespaced, rewritten_records, rewritten_history, id_map


def _record_entries(
    draft: HandoffDraft,
    provenance: ProvenanceLedger,
    entries: list[dict[str, Any]],
    origin: CallOrigin,
) -> None:
    for entry in entries:
        if not entry.get("id"):
            continue
        draft.upsert_entry(entry)
        provenance.record(
            ProvenanceItem(
                item_kind="entry",
                item_key=str(entry["id"]),
                source_call_id=origin.call_id,
                phase=origin.phase,
                prompt_sha256=origin.prompt_sha256,
                model_reasoning=origin.reasoning,
                parent_call_ids=origin.parent_call_ids,
            )
        )


def _record_records(
    draft: HandoffDraft,
    provenance: ProvenanceLedger,
    records: list[dict[str, Any]],
    origin: CallOrigin,
) -> None:
    for record in records:
        key = str(record.get("key") or record.get("id") or "").strip()
        if not key:
            continue
        draft.upsert_record(record)
        provenance.record(
            ProvenanceItem(
                item_kind="record",
                item_key=key,
                source_call_id=origin.call_id,
                phase=origin.phase,
                prompt_sha256=origin.prompt_sha256,
                model_reasoning=origin.reasoning,
                parent_call_ids=origin.parent_call_ids,
            )
        )


def _record_history(
    draft: HandoffDraft,
    provenance: ProvenanceLedger,
    history_rows: list[dict[str, Any]],
    origin: CallOrigin,
) -> None:
    for row in history_rows:
        subject = str(row.get("subject") or "").strip()
        if not subject:
            continue
        draft.upsert_history(row)
        provenance.record(
            ProvenanceItem(
                item_kind="history",
                item_key=subject,
                source_call_id=origin.call_id,
                phase=origin.phase,
                prompt_sha256=origin.prompt_sha256,
                model_reasoning=origin.reasoning,
                parent_call_ids=origin.parent_call_ids,
            )
        )


def normalize_quote_line(line: str) -> str:
    """Normalize whitespace and strip leading unified-diff ``+/-`` markers on one quote line."""

    stripped = line.strip()
    if stripped.startswith(("+", "-")) and not stripped.startswith(("+++", "---")):
        stripped = stripped[1:].strip()
    return _WHITESPACE.sub(" ", stripped)


def validate_quote_grounding(quote: str, corpus: str, *, min_chars: int = 6) -> bool:
    """Verify a non-empty quote occurs in ``corpus`` (tolerating whitespace and diff prefixes)."""

    raw = quote.strip()
    if len(raw) < min_chars or not corpus:
        return False
    corpus_lines = [normalize_quote_line(line) for line in corpus.splitlines()]
    corpus_norm = " ".join(line for line in corpus_lines if line)
    corpus_low = corpus_norm.lower()
    quote_lines = [normalize_quote_line(line) for line in raw.splitlines()]
    quote_lines = [line for line in quote_lines if line]
    if not quote_lines:
        return False
    joined = " ".join(quote_lines)
    if len(joined) >= min_chars and (joined in corpus_norm or joined.lower() in corpus_low):
        return True
    non_trivial = [line for line in quote_lines if len(line) >= min_chars]
    if not non_trivial:
        return False
    matched = sum(1 for line in non_trivial if line in corpus_norm or line.lower() in corpus_low)
    return matched * 2 >= len(non_trivial) and matched >= 1


def build_invariant_quote_corpus(brief: dict[str, Any] | None, base: dict[str, Any] | None) -> str:
    """The verbatim text a quote may come from: statement, conditions, exclusions, title."""

    parts: list[str] = []
    for source in (brief, base):
        if not isinstance(source, dict):
            continue
        _collect_record_text(source, parts)
        if isinstance(source.get("fields"), dict):
            _collect_record_text(source["fields"], parts)
    return "\n".join(parts)


def _collect_record_text(mapping: dict[str, Any], parts: list[str]) -> None:
    for key in ("title", "statement", "applicability"):
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    for key in ("conditions", "exclusions"):
        val = mapping.get(key)
        if isinstance(val, list):
            parts.extend(str(item) for item in val if str(item).strip())


def sanitize_keep_record(
    record: dict[str, Any], base_record: dict[str, Any] | None
) -> dict[str, Any]:
    """Normalize an invariant or family ``keep`` list against the stored record."""

    fields = FAMILY_KEEPABLE_FIELDS if record.get("kind") == "family" else INVARIANT_KEEPABLE_FIELDS
    return _sanitize_keep(record, base_record, fields)


def sanitize_keep_entry(
    entry: dict[str, Any], base_record: dict[str, Any] | None
) -> dict[str, Any]:
    """Normalize an attached clause entry that claims unchanged meaning."""

    return _sanitize_keep(entry, base_record, INVARIANT_KEEPABLE_FIELDS)


def _sanitize_keep(
    row: dict[str, Any], base_record: dict[str, Any] | None, allowlist: frozenset[str]
) -> dict[str, Any]:
    cleaned = copy.deepcopy(row)
    if base_record is not None and str(base_record.get("status") or "").lower() == "retired":
        cleaned.pop("keep", None)
        return cleaned
    fields = cleaned.get("fields") if isinstance(cleaned.get("fields"), dict) else None
    supplied = set(fields) if fields is not None else set(cleaned)
    keep = _filter_keep_list(cleaned.get("keep") or (), allowlist, supplied, base_record)
    if base_record is not None:
        keep = _backfill_keep_from_base(keep, allowlist, supplied, base_record)
    if keep:
        cleaned["keep"] = sorted(set(keep))
    else:
        cleaned.pop("keep", None)
    return cleaned


def _filter_keep_list(
    raw_keep: Any,
    allowlist: frozenset[str],
    supplied: set[str],
    base_record: dict[str, Any] | None,
) -> list[str]:
    keep = [
        str(name)
        for name in (raw_keep if isinstance(raw_keep, (list, tuple)) else ())
        if str(name) in allowlist and str(name) not in supplied
    ]
    if base_record is None:
        return keep
    return [name for name in keep if name in base_record]


def _backfill_keep_from_base(
    keep: list[str],
    allowlist: frozenset[str],
    supplied: set[str],
    base_record: dict[str, Any],
) -> list[str]:
    result = list(keep)
    for name in sorted(allowlist):
        if name in supplied or name in result:
            continue
        if base_record.get(name) not in (None, "", [], {}):
            result.append(name)
    return result


def load_stored_record(memory_root: Path, record_path: str | None) -> dict[str, Any] | None:
    """Read one stored record JSON, or ``None`` when the path names none."""

    if not record_path:
        return None
    path = memory_root / record_path
    if not path.is_file():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return document if isinstance(document, dict) else None


def canonical_hunk_id(hunk: dict[str, Any], index: int = 0) -> str:
    """A stable identity for one hunk document."""

    subject = str(hunk.get("hunkSubject") or "")
    if subject:
        return subject
    path = str(hunk.get("path") or "")
    span = hunk.get("candidateSpan") or hunk.get("baseSpan") or [0, 0]
    digest = hashlib.sha256(
        json.dumps([path, span, hunk.get("diffText")], sort_keys=True).encode()
    ).hexdigest()
    return f"hunk:{digest[:16]}:{index}"


def deduplicate_hunk_diff_blocks(hunks: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse duplicate diff texts into compact backreferences to the first hunk."""

    seen_text: dict[str, str] = {}
    out: list[dict[str, Any]] = []
    for index, hunk in enumerate(hunks):
        diff_text = str(hunk.get("diffText") or "")
        hunk_id = str(hunk.get("hunk_id") or canonical_hunk_id(hunk, index))
        if diff_text and diff_text in seen_text:
            slim = {key: val for key, val in hunk.items() if key != "diffText"}
            slim["sameDiffAsHunkId"] = seen_text[diff_text]
            out.append(slim)
            continue
        if diff_text:
            seen_text[diff_text] = hunk_id
        out.append(dict(hunk))
    return out


def partition_hunks_with_local_dedup(
    hunks: Sequence[dict[str, Any]],
    *,
    token_gate: Any,
    base_overhead_tokens: int,
    slice_label: str,
    compact_json: bool = True,
) -> list[list[dict[str, Any]]]:
    """Deduplicate hunk blocks and pack them into calls within the slice cap."""

    del compact_json
    unique = deduplicate_hunk_diff_blocks(hunks)
    return token_gate.partition_items(
        unique,
        render_item=lambda hunk: json.dumps(hunk, separators=(",", ":"), ensure_ascii=False),
        base_overhead_tokens=base_overhead_tokens,
        slice_label=slice_label,
    )


def _hunk_line_range(span: Any) -> tuple[int, int] | None:
    if not isinstance(span, (list, tuple)) or len(span) != 2:
        return None
    try:
        start, count = int(span[0]), int(span[1])
    except (TypeError, ValueError):
        return None
    if start <= 0 and count <= 0:
        return None
    return start, start + max(count, 1) - 1


def _anchor_line_range(span: Any) -> tuple[int, int] | None:
    if not isinstance(span, (list, tuple)) or len(span) != 2:
        return None
    try:
        start, end = int(span[0]), int(span[1])
    except (TypeError, ValueError):
        return None
    return (start, end) if start > 0 and end >= start else None


def _ranges_overlap(first: tuple[int, int] | None, second: tuple[int, int] | None) -> bool:
    if first is None or second is None:
        return False
    return first[0] <= second[1] and second[0] <= first[1]


def hunk_intersects_anchor(hunk: dict[str, Any], anchor: dict[str, Any]) -> bool:
    """Return True when ``hunk`` overlaps ``anchor`` by file and line span at B or C."""

    h_path = str(hunk.get("path") or "")
    a_path_b = str(anchor.get("path") or "")
    a_path_c = str(anchor.get("renamedTo") or a_path_b)
    if not h_path or h_path not in (a_path_b, a_path_c):
        return False
    a_base = _anchor_line_range(anchor.get("baseSpan"))
    if a_base is None and isinstance(anchor.get("anchor"), dict):
        a_base = _anchor_line_range(anchor["anchor"].get("lines"))
    a_cand = _anchor_line_range(anchor.get("candidateSpan"))
    if h_path == a_path_b and _ranges_overlap(a_base, _hunk_line_range(hunk.get("baseSpan"))):
        return True
    if h_path == a_path_c and _ranges_overlap(a_cand, _hunk_line_range(hunk.get("candidateSpan"))):
        return True
    return a_base is None and a_cand is None and anchor.get("entryClass") != "unchanged"


def _partition_anchors_by_kind(
    item: dict[str, Any], realization_entries: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    anchors = [a for a in (item.get("anchors") or ()) if isinstance(a, dict)]
    sidecars = [e for e in realization_entries if isinstance(e, dict)]
    real_anchors = [a for a in anchors if str(a.get("entryKind") or "") != "proof"]
    real_anchors.extend(e for e in sidecars if str(e.get("section") or "") != "proves")
    proof_anchors = [a for a in anchors if str(a.get("entryKind") or "") == "proof"]
    proof_anchors.extend(e for e in sidecars if str(e.get("section") or "") == "proves")
    return real_anchors, proof_anchors


def split_hunks_realization_vs_proof(
    item: dict[str, Any],
    realization_entries: list[dict[str, Any]],
    extra_diffs: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Classify hunks by anchor entryKind/section into realization, proof, and non-anchor."""

    real_anchors, proof_anchors = _partition_anchors_by_kind(item, realization_entries)
    realization, proof, other = _classify_item_hunks(
        item.get("hunks") or (), real_anchors, proof_anchors
    )
    seen_ids = {str(h["hunk_id"]) for h in (*realization, *proof, *other)}
    for fp, diff_txt in sorted((extra_diffs or {}).items()):
        hid = f"file_diff:{fp}"
        if diff_txt and hid not in seen_ids:
            seen_ids.add(hid)
            other.append({"hunk_id": hid, "path": fp, "diffText": diff_txt})
    return realization, proof, other


def _classify_item_hunks(
    raw_hunks: Any,
    real_anchors: list[dict[str, Any]],
    proof_anchors: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    realization: list[dict[str, Any]] = []
    proof: list[dict[str, Any]] = []
    other: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_hunks):
        if not isinstance(raw, dict):
            continue
        hid = canonical_hunk_id(raw, index)
        if hid in seen:
            continue
        seen.add(hid)
        tagged = {"hunk_id": hid, **raw}
        if any(hunk_intersects_anchor(tagged, anc) for anc in real_anchors):
            realization.append(tagged)
        elif any(hunk_intersects_anchor(tagged, anc) for anc in proof_anchors):
            proof.append(tagged)
        else:
            other.append(tagged)
    return realization, proof, other


def extract_proof_hunk_critical_lines(hunk: dict[str, Any]) -> list[str]:
    """Extract changed assertion, expectation, raises, and test-definition lines from a proof hunk."""

    critical: list[str] = []
    for raw in str(hunk.get("diffText") or "").splitlines():
        if raw.startswith(("+++", "---")) or not raw.startswith(("+", "-")):
            continue
        if _PROOF_CRITICAL_RE.search(raw):
            critical.append(raw)
    return critical


def proof_hunk_has_changed_expected_value(critical_lines: Sequence[str]) -> bool:
    """Return True when a proof hunk both removes and adds distinct assertion lines."""

    removed = [ln for ln in critical_lines if ln.startswith("-") and _PROOF_ASSERTION_RE.search(ln)]
    added = [ln for ln in critical_lines if ln.startswith("+") and _PROOF_ASSERTION_RE.search(ln)]
    if not (removed and added):
        return False
    return {" ".join(ln[1:].split()) for ln in removed} != {
        " ".join(ln[1:].split()) for ln in added
    }


def validate_hunk_map_coverage(
    expected_hunks: list[dict[str, Any]],
    chunk_results: Sequence[dict[str, Any] | None],
    *,
    invariant_id: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify 100% hunk coverage across map chunks, returning ``(summaries, unclear_hunks)``."""

    expected = {str(h["hunk_id"]): h for h in expected_hunks}
    if not expected:
        return [], []
    if not chunk_results:
        raise HarnessAbort(
            StopReason.LLM_SCHEMA_INVALID,
            f"Phase 2b map for {invariant_id}: received zero chunk results for {len(expected)} hunk(s).",
        )
    summaries_by_id = _parse_map_chunk_summaries(expected, chunk_results, invariant_id)
    missing = [hid for hid in expected if hid not in summaries_by_id]
    if missing:
        raise HarnessAbort(
            StopReason.LLM_SCHEMA_INVALID,
            f"Phase 2b map for {invariant_id}: incomplete hunk coverage ({len(missing)} missing): {missing[:10]}",
        )
    summaries = [summaries_by_id[hid] for hid in expected]
    unclear = [
        expected[hid] for hid in expected if summaries_by_id[hid]["behaviour_change"] == "unclear"
    ]
    return summaries, unclear


def _parse_map_chunk_summaries(
    expected: dict[str, dict[str, Any]],
    chunk_results: Sequence[dict[str, Any] | None],
    invariant_id: str,
) -> dict[str, dict[str, Any]]:
    summaries_by_id: dict[str, dict[str, Any]] = {}
    for idx, res in enumerate(chunk_results):
        if not isinstance(res, dict) or not isinstance(res.get("hunk_summaries"), list):
            raise HarnessAbort(
                StopReason.LLM_SCHEMA_INVALID,
                f"Phase 2b map for {invariant_id}: chunk {idx} returned malformed hunk_summaries.",
            )
        for row in res["hunk_summaries"]:
            parsed = _validate_map_summary_row(row, expected, invariant_id)
            if parsed is not None:
                summaries_by_id[parsed["hunk_id"]] = parsed
    return summaries_by_id


def _validate_map_summary_row(
    row: Any, expected: dict[str, dict[str, Any]], invariant_id: str
) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    hid = str(row.get("hunk_id") or "").strip()
    if hid not in expected:
        return None
    bc = str(row.get("behaviour_change") or "").strip().lower()
    if bc not in ("yes", "no", "unclear"):
        raise HarnessAbort(
            StopReason.LLM_SCHEMA_INVALID,
            f"Phase 2b map for {invariant_id}: hunk {hid} has invalid behaviour_change={bc!r}.",
        )
    return {
        "hunk_id": hid,
        "touches_condition": list(row.get("touches_condition") or ()),
        "touches_exclusion": list(row.get("touches_exclusion") or ()),
        "behaviour_change": bc,
        "quote": str(row.get("quote") or ""),
        "entry_ids": [str(x) for x in (row.get("entry_ids") or ())],
        "test_nodeids": [str(x) for x in (row.get("test_nodeids") or ())],
    }


def scope_verified_tests_for_invariant(
    verified_tests: dict[str, list[str]],
    anchors: list[dict[str, Any]],
    hunks: list[dict[str, Any]],
    realization_entries: list[dict[str, Any]],
    mapped_summaries: list[dict[str, Any]],
) -> dict[str, list[str]]:
    """Keep verified tests whose path or nodeid is referenced by this invariant's inputs."""

    relevant = _collect_relevant_paths(anchors, hunks, realization_entries)
    extra_nodeids = _collect_mapped_test_nodeids(mapped_summaries, relevant)
    scoped: dict[str, list[str]] = {}
    for fp, nodeids in verified_tests.items():
        if fp in relevant:
            scoped[fp] = list(nodeids)
        else:
            hits = [nid for nid in nodeids if nid in extra_nodeids]
            if hits:
                scoped[fp] = hits
    return scoped


def _collect_relevant_paths(
    anchors: list[dict[str, Any]],
    hunks: list[dict[str, Any]],
    realization_entries: list[dict[str, Any]],
) -> set[str]:
    paths: set[str] = set()
    for anchor in anchors:
        for key in ("path", "renamedTo"):
            if anchor.get(key):
                paths.add(str(anchor[key]))
    for source in (*hunks, *realization_entries):
        if source.get("path"):
            paths.add(str(source["path"]))
    return paths


def _collect_mapped_test_nodeids(
    mapped_summaries: list[dict[str, Any]], relevant_paths: set[str]
) -> set[str]:
    extra: set[str] = set()
    for summary in mapped_summaries:
        for nid in summary.get("test_nodeids") or ():
            token = str(nid)
            extra.add(token)
            if "::" in token:
                relevant_paths.add(token.split("::", 1)[0])
    return extra


def _is_test_path(path: str) -> bool:
    name = Path(path).name
    return (
        "/tests/" in f"/{path}" or name.startswith("test_") or ".test." in name or ".spec." in name
    )


def _same_file_invariants(document: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for entry in document.get("realizes") or ():
        if isinstance(entry, dict):
            invariant_id = str(entry.get("invariant") or "")
            if invariant_id.startswith("INV-") and invariant_id not in ids:
                ids.append(invariant_id)
    return ids


def _read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return document if isinstance(document, dict) else None


def load_same_file_live_invariants(
    memory_root: Path, changed_paths: list[str]
) -> tuple[
    dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]], dict[str, str], dict[str, set[str]]
]:
    """Live invariants whose realizations touch a changed non-test source file."""

    onboarding = memory_root / "onboarding"
    by_path: dict[str, list[dict[str, Any]]] = {}
    base_by_id: dict[str, dict[str, Any]] = {}
    record_path_by_id: dict[str, str] = {}
    realizes_by_file: dict[str, set[str]] = {}
    changed = {path for path in changed_paths if not _is_test_path(path)}
    if not onboarding.is_dir():
        return by_path, base_by_id, record_path_by_id, realizes_by_file
    for sidecar in sorted(onboarding.rglob("*.json")):
        _collect_sidecar_same_file(
            memory_root,
            sidecar,
            changed,
            (by_path, base_by_id, record_path_by_id, realizes_by_file),
        )
    return by_path, base_by_id, record_path_by_id, realizes_by_file


def _collect_sidecar_same_file(
    memory_root: Path,
    sidecar: Path,
    changed: set[str],
    buckets: tuple[
        dict[str, list[dict[str, Any]]],
        dict[str, dict[str, Any]],
        dict[str, str],
        dict[str, set[str]],
    ],
) -> None:
    document = _read_json_object(sidecar)
    if document is None:
        return
    path = str(document.get("path") or "")
    if path not in changed:
        return
    by_path, base_by_id, record_path_by_id, realizes_by_file = buckets
    for invariant_id in _same_file_invariants(document):
        realizes_by_file.setdefault(path, set()).add(invariant_id)
        if invariant_id in base_by_id:
            continue
        record = _find_invariant_record(memory_root, invariant_id)
        if record is None or str(record.get("status") or "").lower() == "retired":
            continue
        base_by_id[invariant_id] = record
        record_path_by_id[invariant_id] = str(record.get("_path") or "")
        by_path.setdefault(path, []).append(
            {
                "id": invariant_id,
                "title": record.get("title"),
                "statement": record.get("statement"),
                "status": record.get("status"),
            }
        )


def _find_invariant_record(memory_root: Path, invariant_id: str) -> dict[str, Any] | None:
    directory = memory_root / "knowledge" / "invariants"
    if not directory.is_dir():
        return None
    for candidate in directory.glob(f"{invariant_id}-*.json"):
        record = _read_json_object(candidate)
        if record is not None:
            record["_path"] = candidate.relative_to(memory_root).as_posix()
            return record
    return None


def item_hunks_by_path(bundle: dict[str, Any], path: str) -> list[dict[str, Any]]:
    """The bundle's unexplained hunks for one source path, with dedup groups collapsed."""

    found: list[dict[str, Any]] = []
    seen_groups: set[str] = set()
    for item in bundle.get("unexplainedHunks") or ():
        if str(item.get("path") or "") != path or item.get("satisfiedBy"):
            continue
        group = str(item.get("identicalGroupId") or "")
        if group:
            if group in seen_groups:
                continue
            seen_groups.add(group)
        found.append(item)
    return found


__all__ = [
    "CallOrigin",
    "EmittedBatch",
    "build_invariant_quote_corpus",
    "canonical_hunk_id",
    "deduplicate_hunk_diff_blocks",
    "extract_proof_hunk_critical_lines",
    "hunk_intersects_anchor",
    "item_hunks_by_path",
    "load_same_file_live_invariants",
    "load_stored_record",
    "normalize_quote_line",
    "partition_hunks_with_local_dedup",
    "proof_hunk_has_changed_expected_value",
    "register_emitted",
    "sanitize_keep_entry",
    "sanitize_keep_record",
    "scope_verified_tests_for_invariant",
    "split_hunks_realization_vs_proof",
    "validate_hunk_map_coverage",
    "validate_quote_grounding",
]
