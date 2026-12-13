"""Target derivation and strict target confinement for scoped Reviewer MF-* memory repair.

Derives allowed onboarding cards, knowledge record IDs, history subjects, and
authorized ``INV-*`` rejudgment subjects strictly from sealed Reviewer finding
descriptions and verdict file references. Enforces confinement both at patch
validation time (refusing well-formed off-target patches) and at working-tree
diff time against a pre-repair memory snapshot.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.models.knowledge_files.documents import KNOWLEDGE_ROOT, RECORD_DIRECTORIES
from agents_remember.models.knowledge_files.ids import RECORD_PREFIXES

from .card_editor import resolve_confined_card_path
from .config import HarnessAbort, StopReason

_PREFIX_TO_SUBDIR: dict[str, str] = {
    prefix: RECORD_DIRECTORIES[kind] for kind, prefix in RECORD_PREFIXES.items()
}
_ALL_RECORD_PREFIXES = tuple(sorted({"INV", *_PREFIX_TO_SUBDIR}))
_RECORD_ID_RE = re.compile(rf"\b(?:{'|'.join(_ALL_RECORD_PREFIXES)})-[A-Z0-9]+\b")
_INV_ID_RE = re.compile(r"\b(INV-[A-Z0-9]+)\b")
_HISTORY_SUBJECT_RE = re.compile(
    r"\b(?:hunk|file|onboarding|reconsider|planned):[A-Za-z0-9_.:/#-]+"
)
_MD_PATH_RE = re.compile(r"(?<![A-Za-z0-9_/-])((?:onboarding/)?[A-Za-z0-9_./-]+\.md)\b")
_SOURCE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_/-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.(?:py|ts|tsx|js|jsx|json|toml|sh|rs))\b"
)
_CARD_KEYWORDS_RE = re.compile(
    r"\b(?:card|onboarding|overview|citation|sidecar|anchor|prose|markdown|heading|r80\.7|r198)\b",
    re.IGNORECASE,
)
_KNOWLEDGE_KEYWORDS_RE = re.compile(
    r"\b(?:invariant|family|dependent|weakness|decision|assumption|constraint|history|"
    r"disposition|deferral|redefer|om-6|record|proof|realization|stands_on|rejudg|moved|changed|"
    r"extended|no_impact|dpd-|inv-|fam-|dec-|wkn-)\b",
    re.IGNORECASE,
)
_ROUTE_INDEX_KEYWORDS_RE = re.compile(
    r"\b(?:route[\s_-]*index|index\.md|route_index_refresh)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class SealedFindingSpec:
    """One immutable sealed finding from canonical ``memoryReviewState``."""

    finding_id: str
    description: str


@dataclass(frozen=True, slots=True)
class RepairVerdictSpec:
    """Immutable verdict payload produced by ``role_pipeline_repair`` for ``_curate-execution``."""

    review_round: int
    repair_round: int
    expected_memory_tree: str
    expected_code_tree: str
    checkpoint_path: Path
    verdict_ref: str
    verdict_file_path: Path
    remaining_finding_ids: tuple[str, ...]
    sealed_findings: tuple[SealedFindingSpec, ...]
    all_sealed_finding_ids: tuple[str, ...] = ()
    verdict_file_sha256: str = ""
    verdict_file_text: str = ""


@dataclass(frozen=True, slots=True)
class RepairTargetScope:
    """Allowed targets derived strictly from sealed finding descriptions and verdict refs."""

    allowed_cards: frozenset[str]
    allowed_record_ids: frozenset[str]
    allowed_rejudgment_subjects: Mapping[str, str]
    allowed_record_findings: Mapping[str, str]
    needs_card_repair: bool
    needs_knowledge_repair: bool
    needs_route_index: bool
    verdict_excerpts: tuple[str, ...]


def _parse_sealed_findings(raw_items: Any) -> tuple[SealedFindingSpec, ...]:
    if not isinstance(raw_items, list):
        return ()
    out: list[SealedFindingSpec] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        fid = str(item.get("findingId") or "").strip()
        desc = str(item.get("description") or "").strip()
        if fid and desc:
            out.append(SealedFindingSpec(finding_id=fid, description=desc))
    return tuple(out)


def _parse_remaining_ids(raw_ids: Any) -> tuple[str, ...]:
    if not isinstance(raw_ids, list):
        return ()
    return tuple(s for fid in raw_ids if (s := str(fid).strip()))


def _str_field(raw: Mapping[str, Any], key: str) -> str:
    val = raw.get(key)
    return str(val) if val else ""


def load_repair_verdict_spec(path: Path) -> RepairVerdictSpec:
    """Load and validate ``repair_verdict.json`` fail-closed."""
    resolved = path.resolve()
    try:
        raw = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"unreadable repair verdict file {resolved}: {error}",
        ) from error
    if not isinstance(raw, dict) or raw.get("schema") != "ar-curation-repair-verdict/v1":
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"invalid repair verdict schema in {resolved}",
        )
    sealed = _parse_sealed_findings(raw.get("sealedFindings"))
    remaining = _parse_remaining_ids(raw.get("remainingFindingIds"))
    if not remaining or not sealed:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            "repair verdict carries zero actionable sealed findings",
        )
    all_sealed = _parse_remaining_ids(raw.get("allSealedFindingIds")) or tuple(
        dict.fromkeys([*remaining, *(f.finding_id for f in sealed)])
    )
    return RepairVerdictSpec(
        review_round=int(raw.get("reviewRound") or 1),
        repair_round=int(raw.get("repairRound") or 2),
        expected_memory_tree=_str_field(raw, "expectedMemoryTree"),
        expected_code_tree=_str_field(raw, "expectedCodeTree"),
        checkpoint_path=Path(_str_field(raw, "checkpointPath")).resolve(),
        verdict_ref=_str_field(raw, "verdictRef"),
        verdict_file_path=Path(_str_field(raw, "verdictFilePath")).resolve(),
        remaining_finding_ids=remaining,
        sealed_findings=sealed,
        all_sealed_finding_ids=all_sealed,
        verdict_file_sha256=_str_field(raw, "verdictFileSha256"),
        verdict_file_text=_str_field(raw, "verdictFileText"),
    )


_ANY_FINDING_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:(?:MF|CF|F|R\d+-F)-\d+|[A-Z][A-Z0-9]*-[A-Z][A-Z0-9]*-F\d+)(?![A-Za-z0-9_-])"
)
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+")
_OWNING_LEAD_RE = re.compile(
    r"^(?:>\s*)?(?:#{1,6}\s+|(?:[-*+]|\d+[.)])\s+)?[*_`~\[\]()]*?"
    r"(?:(?:blocking\s+)?finding\s+)?[*_`~\[\]()]*",
    re.IGNORECASE,
)
_RANGE_TAIL_RE = re.compile(
    r"^\s*(?:\.\.|(?:to|through)\b|[\u2013\u2014-]\s*(?:(?:MF|CF|F|R\d+-F)-\d+|[A-Z][A-Z0-9]*-[A-Z][A-Z0-9]*-F\d+))",
    re.IGNORECASE,
)
_ROUND_HEADING_RE = re.compile(
    r"^#{1,6}\s+(?:memory\s+review\s*[\u2014\u2013-]\s*)?round\s+\d+\b",
    re.IGNORECASE | re.MULTILINE,
)


def _finding_id_pattern(finding_id: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(finding_id)}(?![A-Za-z0-9_-])")


def _latest_round_markdown(text: str) -> str:
    matches = list(_ROUND_HEADING_RE.finditer(text))
    return text[matches[-1].start() :] if matches else text


def _read_verified_verdict_text(verdict: RepairVerdictSpec) -> str:
    try:
        raw_bytes = verdict.verdict_file_path.read_bytes()
        live_text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"unreadable verdict Markdown {verdict.verdict_file_path}: {error}",
        ) from error
    if not live_text.strip():
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"verdict Markdown {verdict.verdict_file_path.name} is empty",
        )
    if verdict.verdict_file_sha256:
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != verdict.verdict_file_sha256:
            raise HarnessAbort(
                StopReason.CHECKPOINT_DRIFT,
                f"verdict Markdown {verdict.verdict_file_path.name} mutated after admission "
                f"(expected={verdict.verdict_file_sha256}, actual={actual_sha})",
            )
        if verdict.verdict_file_text:
            embedded_sha = hashlib.sha256(verdict.verdict_file_text.encode("utf-8")).hexdigest()
            if embedded_sha != verdict.verdict_file_sha256:
                raise HarnessAbort(
                    StopReason.CHECKPOINT_DRIFT,
                    "embedded verdict Markdown digest disagrees with admitted SHA-256",
                )
            return verdict.verdict_file_text
    return live_text


def _line_starts_other_finding(
    line: str,
    finding_id: str,
    other_patterns: Sequence[re.Pattern[str]],
) -> bool:
    if any(pat.search(line) for pat in other_patterns):
        return True
    matches = _ANY_FINDING_ID_RE.findall(line)
    return bool(matches) and finding_id not in matches


def _slice_one_finding_window(
    lines: Sequence[str],
    start: int,
    finding_id: str,
    other_patterns: Sequence[re.Pattern[str]],
) -> str:
    if lines[start].lstrip().startswith("|"):
        return lines[start]
    end = min(len(lines), start + 12)
    out = [lines[start]]
    for idx in range(start + 1, end):
        candidate = lines[idx]
        if (
            _MD_HEADING_RE.match(candidate)
            or candidate.strip() == "---"
            or _line_starts_other_finding(candidate, finding_id, other_patterns)
        ):
            break
        out.append(candidate)
    return "\n".join(out)


def _line_owns_finding(line: str, finding_id: str) -> bool:
    """Return True only when ``line`` owns ``finding_id`` (table first cell or block lead)."""
    stripped = line.strip()
    if not stripped:
        return False
    target = stripped.strip("|").split("|", 1)[0].strip() if stripped.startswith("|") else stripped
    remainder = _OWNING_LEAD_RE.sub("", target, count=1)
    match = re.match(rf"{re.escape(finding_id)}(?![A-Za-z0-9_-])[*_`~\[\]()]*", remainder)
    if not match:
        return False
    return _RANGE_TAIL_RE.match(remainder[match.end() :]) is None


def _extract_verdict_excerpts(verdict: RepairVerdictSpec) -> tuple[tuple[str, str], ...]:
    """Slice strictly inside the latest round section around finding-owning rows or blocks."""
    text = _latest_round_markdown(_read_verified_verdict_text(verdict))
    lines = text.splitlines()
    all_ids = tuple(
        dict.fromkeys([*verdict.all_sealed_finding_ids, *verdict.remaining_finding_ids])
    )
    excerpts: list[tuple[str, str]] = []
    seen: set[tuple[str, int]] = set()
    for fid in verdict.remaining_finding_ids:
        other_pats = tuple(_finding_id_pattern(oid) for oid in all_ids if oid != fid)
        for idx, line in enumerate(lines):
            if _line_owns_finding(line, fid) and (fid, idx) not in seen:
                seen.add((fid, idx))
                excerpts.append((fid, _slice_one_finding_window(lines, idx, fid, other_pats)))
    if not excerpts:
        raise HarnessAbort(
            StopReason.REPAIR_TARGET_VIOLATION,
            f"verdict file {verdict.verdict_file_path.name} does not mention any remaining sealed "
            f"finding ID ({list(verdict.remaining_finding_ids)}) in its latest round section; "
            "refusing unrelated report",
        )
    return tuple(excerpts)


def _normalize_card_rel(memory_root: Path, raw_path: str) -> str | None:
    cleaned = raw_path.strip().lstrip("/")
    if not cleaned:
        return None
    if cleaned.lower() in {"index.md", "memory.md", "readme.md"}:
        return None
    if cleaned.startswith(("docs/", "notes/", "role-reports/", "scratch/")):
        return None
    candidate = cleaned if cleaned.startswith("onboarding/") else f"onboarding/{cleaned}"
    try:
        resolved = resolve_confined_card_path(memory_root, candidate)
    except ValueError:
        return None
    if resolved.is_file() or cleaned.startswith("onboarding/"):
        return (
            f"onboarding/{resolved.relative_to((memory_root / 'onboarding').resolve()).as_posix()}"
        )
    return None


def _absorb_text_records(
    text: str,
    finding_id: str,
    allowed_records: set[str],
    record_findings: dict[str, str],
) -> None:
    for rid in _RECORD_ID_RE.findall(text):
        allowed_records.add(rid)
        if finding_id:
            record_findings.setdefault(rid, finding_id)
    for subj in _HISTORY_SUBJECT_RE.findall(text):
        allowed_records.add(subj)
        if finding_id:
            record_findings.setdefault(subj, finding_id)


def _collect_finding_records_and_rejudgments(
    verdict: RepairVerdictSpec,
    excerpts: Sequence[tuple[str, str]],
) -> tuple[set[str], dict[str, str], dict[str, str]]:
    allowed_records: set[str] = set()
    rejudgments: dict[str, str] = {}
    record_findings: dict[str, str] = {}
    for finding in verdict.sealed_findings:
        for inv_id in _INV_ID_RE.findall(finding.description):
            rejudgments.setdefault(inv_id, finding.finding_id)
        _absorb_text_records(
            finding.description, finding.finding_id, allowed_records, record_findings
        )
    for finding_id, text in excerpts:
        _absorb_text_records(text, finding_id, allowed_records, record_findings)
        for inv_id in _INV_ID_RE.findall(text):
            rejudgments.setdefault(inv_id, finding_id)
    return allowed_records, rejudgments, record_findings


def _extract_cards_from_text(memory_root: Path, text: str, *, mentions_cards: bool) -> set[str]:
    cards: set[str] = set()
    for md in _MD_PATH_RE.findall(text):
        if (norm := _normalize_card_rel(memory_root, md)) is not None:
            cards.add(norm)
    if mentions_cards:
        for src in _SOURCE_PATH_RE.findall(text):
            norm = _normalize_card_rel(memory_root, f"onboarding/{src}.md")
            if norm is not None and (memory_root / norm).is_file():
                cards.add(norm)
    return cards


def _collect_allowed_cards(
    memory_root: Path,
    combined_texts: Sequence[str],
    allowed_records: set[str],
    *,
    mentions_cards: bool,
) -> set[str]:
    allowed_cards: set[str] = set()
    for text in combined_texts:
        allowed_cards.update(
            _extract_cards_from_text(memory_root, text, mentions_cards=mentions_cards)
        )
    for subj in list(allowed_records):
        if subj.startswith("onboarding:"):
            src_rel = subj.removeprefix("onboarding:").strip()
            if (norm := _normalize_card_rel(memory_root, f"onboarding/{src_rel}.md")) is not None:
                allowed_cards.add(norm)
    for card_rel in allowed_cards:
        src_rel = card_rel.removeprefix("onboarding/").removesuffix(".md")
        if src_rel and not src_rel.endswith("OVERVIEW"):
            allowed_records.add(f"onboarding:{src_rel}")
    return allowed_cards


def derive_repair_target_scope(
    memory_root: Path,
    verdict: RepairVerdictSpec,
) -> RepairTargetScope:
    """Derive allowed cards, records, and rejudgment subjects strictly from findings & verdict."""
    attributed_excerpts = _extract_verdict_excerpts(verdict)
    excerpt_texts = tuple(text for _fid, text in attributed_excerpts)
    allowed_records, rejudgments, record_findings = _collect_finding_records_and_rejudgments(
        verdict, attributed_excerpts
    )
    combined_texts = [*(f.description for f in verdict.sealed_findings), *excerpt_texts]
    full_blob = "\n".join(combined_texts)
    mentions_cards = bool(_CARD_KEYWORDS_RE.search(full_blob))
    allowed_cards = _collect_allowed_cards(
        memory_root, combined_texts, allowed_records, mentions_cards=mentions_cards
    )
    needs_card = bool(allowed_cards) and (
        mentions_cards or not allowed_records or any(c in full_blob for c in allowed_cards)
    )
    non_onboarding_records = [r for r in allowed_records if not r.startswith("onboarding:")]
    finding_blob = "\n".join(f.description for f in verdict.sealed_findings)
    needs_knowledge = bool(
        non_onboarding_records or (allowed_records and _KNOWLEDGE_KEYWORDS_RE.search(finding_blob))
    )
    needs_route = bool(_ROUTE_INDEX_KEYWORDS_RE.search(full_blob) or needs_card or needs_knowledge)
    return RepairTargetScope(
        allowed_cards=frozenset(allowed_cards),
        allowed_record_ids=frozenset(allowed_records),
        allowed_rejudgment_subjects=rejudgments,
        allowed_record_findings=record_findings,
        needs_card_repair=needs_card,
        needs_knowledge_repair=needs_knowledge,
        needs_route_index=needs_route,
        verdict_excerpts=excerpt_texts,
    )


def _check_mapping_section_targets(
    rows: Any,
    section: str,
    keys: tuple[str, ...],
    allowed: frozenset[str],
) -> list[str]:
    violations: list[str] = []
    for idx, row in enumerate(rows or (), start=1):
        if not isinstance(row, Mapping):
            violations.append(f"{section}[{idx}] must be a mapping with target key(s) {keys}")
            continue
        found = [(k, val) for k in keys if (val := str(row.get(k) or "").strip())]
        if not found:
            violations.append(f"{section}[{idx}] is missing a non-empty target in {keys}")
            continue
        for key_name, target in found:
            if target not in allowed:
                violations.append(
                    f"{section}[{idx}].{key_name} targets off-scope item {target!r} "
                    f"(allowed: {sorted(allowed)})"
                )
    return violations


def _allowed_entry_removal_ids(
    scope: RepairTargetScope, draft_entries: Sequence[Mapping[str, Any]] | None
) -> frozenset[str]:
    allowed = set(scope.allowed_record_ids)
    for entry in draft_entries or ():
        inv_id = str(entry.get("invariant_id") or "").strip()
        if inv_id in scope.allowed_record_ids:
            for key in ("id", "entry_id", "key", "invariant_id"):
                if val := str(entry.get(key) or "").strip():
                    allowed.add(val)
    return frozenset(allowed)


def check_patch_target_confinement(
    patch: Mapping[str, Any],
    scope: RepairTargetScope,
    *,
    draft_entries: Sequence[Mapping[str, Any]] | None = None,
) -> list[str]:
    """Return confinement violations for any patch touching records/subjects outside ``scope``."""
    allowed = scope.allowed_record_ids
    violations: list[str] = []
    violations.extend(
        _check_mapping_section_targets(
            patch.get("upsert_entries"), "upsert_entries", ("invariant_id",), allowed
        )
    )
    violations.extend(
        _check_mapping_section_targets(
            patch.get("upsert_records"), "upsert_records", ("id", "key"), allowed
        )
    )
    violations.extend(
        _check_mapping_section_targets(
            patch.get("upsert_history"), "upsert_history", ("subject",), allowed
        )
    )
    allowed_entries = _allowed_entry_removal_ids(scope, draft_entries)
    for field_name, allowed_set in (
        ("remove_entry_ids", allowed_entries),
        ("remove_record_keys", allowed),
        ("remove_history_subjects", allowed),
    ):
        for idx, target in enumerate(patch.get(field_name) or (), start=1):
            val = str(target or "").strip()
            if not val:
                violations.append(f"{field_name}[{idx}] is empty")
            elif val not in allowed_set:
                violations.append(
                    f"{field_name}[{idx}] targets off-scope item {val!r} "
                    f"(allowed: {sorted(allowed_set)})"
                )
    rejudge_allowed = frozenset(scope.allowed_rejudgment_subjects)
    violations.extend(
        _check_mapping_section_targets(
            patch.get("request_fresh_rejudgment_subjects"),
            "request_fresh_rejudgment_subjects",
            ("subject",),
            rejudge_allowed,
        )
    )
    return violations


def check_merged_work_confinement(
    entries: Sequence[Mapping[str, Any]],
    records: Sequence[Mapping[str, Any]],
    history: Sequence[Mapping[str, Any]],
    scope: RepairTargetScope,
) -> list[str]:
    """Validate final merged incremental entries, records, and history BEFORE promote/commit."""
    allowed = scope.allowed_record_ids
    return [
        *_check_mapping_section_targets(entries, "merged.entries", ("invariant_id",), allowed),
        *_check_mapping_section_targets(records, "merged.records", ("id", "key"), allowed),
        *_check_mapping_section_targets(history, "merged.history", ("subject",), allowed),
    ]


def capture_memory_bytes_snapshot(memory_root: Path) -> dict[str, bytes]:
    """Capture raw bytes of every non-``.git`` file under ``memory_root`` for full rollback."""
    root = memory_root.resolve()
    snap: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        snap[rel] = path.read_bytes()
    return snap


def _prune_empty_parents(start: Path, root: Path) -> None:
    parent = start
    while parent != root and parent.is_dir():
        try:
            parent.rmdir()
        except OSError:
            return
        parent = parent.parent


def restore_memory_bytes_snapshot(memory_root: Path, snapshot: Mapping[str, bytes]) -> None:
    """Restore ``memory_root`` byte-for-byte to ``snapshot``, removing newly created files."""
    root = memory_root.resolve()
    current_paths = {
        rel
        for path in root.rglob("*")
        if path.is_file()
        and (rel := path.relative_to(root).as_posix()) != ".git"
        and not rel.startswith(".git/")
    }
    for extra in sorted(current_paths - set(snapshot), reverse=True):
        target = root / extra
        target.unlink(missing_ok=True)
        _prune_empty_parents(target.parent, root)
    for rel, raw_bytes in snapshot.items():
        target = root / rel
        if not (target.is_file() and target.read_bytes() == raw_bytes):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw_bytes)


def snapshot_memory_files(memory_root: Path) -> dict[str, bytes]:
    """Capture a lightweight SHA-256 map of every non-``.git`` file under ``memory_root``."""
    return {
        rel: hashlib.sha256(raw).digest()
        for rel, raw in capture_memory_bytes_snapshot(memory_root).items()
    }


def _is_mechanical_memory_path(rel: str, *, leaf_id: str = "") -> bool:
    if rel == "INDEX.md" or rel.endswith("/INDEX.md") or rel.startswith("briefs/"):
        return True
    if leaf_id and rel == f"{KNOWLEDGE_ROOT}/history/{leaf_id}.json":
        return True
    return rel == f"{KNOWLEDGE_ROOT}/layout.json"


def _is_allowed_card_or_sidecar_path(rel: str, scope: RepairTargetScope) -> bool:
    for card_rel in scope.allowed_cards:
        sidecar_rel = Path(card_rel).with_suffix(".json").as_posix()
        if rel in {card_rel, sidecar_rel, f"{card_rel}.entry.json"}:
            return True
    return False


_RECORD_PREFIXES = ("INV-", *(f"{p}-" for p in _PREFIX_TO_SUBDIR))


def _is_allowed_record_path(rel: str, scope: RepairTargetScope) -> bool:
    if not rel.startswith(f"{KNOWLEDGE_ROOT}/"):
        return False
    name = Path(rel).name
    return any(
        rid.startswith(_RECORD_PREFIXES) and name.startswith(rid)
        for rid in scope.allowed_record_ids
    )


def verify_memory_diff_confinement(
    memory_root: Path,
    pre_snapshot: Mapping[str, bytes],
    scope: RepairTargetScope,
    *,
    leaf_id: str = "",
) -> list[str]:
    """Return every memory file changed/added/deleted outside ``scope`` + mechanical refreshes."""
    post_snapshot = snapshot_memory_files(memory_root)
    all_paths = sorted(set(pre_snapshot) | set(post_snapshot))
    off_target: list[str] = []
    for rel in all_paths:
        if pre_snapshot.get(rel) == post_snapshot.get(rel):
            continue
        if (
            _is_mechanical_memory_path(rel, leaf_id=leaf_id)
            or _is_allowed_card_or_sidecar_path(rel, scope)
            or _is_allowed_record_path(rel, scope)
        ):
            continue
        off_target.append(rel)
    return off_target


__all__ = [
    "RepairTargetScope",
    "RepairVerdictSpec",
    "SealedFindingSpec",
    "capture_memory_bytes_snapshot",
    "check_merged_work_confinement",
    "check_patch_target_confinement",
    "derive_repair_target_scope",
    "load_repair_verdict_spec",
    "restore_memory_bytes_snapshot",
    "snapshot_memory_files",
    "verify_memory_diff_confinement",
]
