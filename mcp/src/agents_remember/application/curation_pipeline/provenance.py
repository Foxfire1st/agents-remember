"""The run ledger: every emitted row's call, prompt and model reasoning, plus the flip ban.

Provenance is not a narrative. Each handoff row names the exact call that produced it and the
digest of the prompt that call saw, so a reviewer can replay the decision from ``llm_calls.jsonl``
alone. Rows a deterministic alignment creates name that alignment instead. A repair patch that
silently changes a disposition (including remove-then-reupsert or whitespace-padded subjects) is
refused; changing a judgment requires a fresh re-judgment.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import HarnessAbort, StopReason


@dataclass(frozen=True, slots=True)
class ProvenanceItem:
    """One emitted row's origin: the call, its prompt digest and the model's own reasoning."""

    item_kind: str
    item_key: str
    source_call_id: str
    phase: str
    prompt_sha256: str = ""
    model_reasoning: str = ""
    parent_call_ids: tuple[str, ...] = ()

    def to_document(self) -> dict[str, Any]:
        return {
            "itemKind": self.item_kind,
            "itemKey": self.item_key,
            "sourceCallId": self.source_call_id,
            "phase": self.phase,
            "promptSha256": self.prompt_sha256,
            "modelReasoning": self.model_reasoning,
            "parentCallIds": list(self.parent_call_ids),
        }


@dataclass(frozen=True, slots=True)
class DispositionFlipRecord:
    """One authorized disposition change produced by a fresh re-judgment call."""

    phase: str
    subject: str
    before_disposition: str
    after_disposition: str
    trigger: str
    fresh_call_id: str
    fresh_prompt_sha256: str

    def to_document(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "subject": self.subject,
            "beforeDisposition": self.before_disposition,
            "afterDisposition": self.after_disposition,
            "trigger": self.trigger,
            "freshCallId": self.fresh_call_id,
            "freshPromptSha256": self.fresh_prompt_sha256,
        }


@dataclass
class ProvenanceLedger:
    """Every call this run made, every row it emitted, and initial baseline dispositions."""

    calls: list[Any] = field(default_factory=list)
    items: list[ProvenanceItem] = field(default_factory=list)
    deterministic_alignments: list[dict[str, Any]] = field(default_factory=list)
    disposition_flips: list[dict[str, Any]] = field(default_factory=list)
    baseline_dispositions: dict[str, str] = field(default_factory=dict)
    started_at: str = field(
        default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    )

    def record_call(self, call: Any) -> None:
        self.calls.append(call)

    def record(self, item: ProvenanceItem) -> None:
        self.items.append(item)

    def snapshot_baseline_dispositions(self, handoff: dict[str, Any]) -> None:
        """Record each history subject's first observed disposition for multi-round flip checks."""

        for subject, disposition in extract_dispositions(handoff).items():
            self.baseline_dispositions.setdefault(subject, disposition)

    def record_flip(self, flip: DispositionFlipRecord) -> None:
        """Log an authorized fresh-rejudgment flip and update the tracked baseline."""

        subject = flip.subject.strip()
        if subject and flip.after_disposition.strip():
            self.baseline_dispositions[subject] = flip.after_disposition.strip()
        self.disposition_flips.append(flip.to_document())

    def verify_handoff_coverage(self, handoff: dict[str, Any], logged_call_ids: set[str]) -> None:
        """Every handoff row must name a recorded origin; a missing one fails the write."""

        by_kind = _index_items_by_kind(self.items)
        missing: list[str] = []
        _check_section_provenance(
            handoff.get("entries") or (), by_kind["entry"], "entry", logged_call_ids, missing
        )
        _check_section_provenance(
            handoff.get("records") or (), by_kind["record"], "record", logged_call_ids, missing
        )
        _check_section_provenance(
            handoff.get("history") or (), by_kind["history"], "history", logged_call_ids, missing
        )
        if missing:
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                "the handoff carries rows with no recorded origin: " + "; ".join(missing[:8]),
            )

    def to_document(self) -> dict[str, Any]:
        return {
            "schema": "ar-curation-provenance/v1",
            "startedAt": self.started_at,
            "finishedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "callCount": len(self.calls),
            "itemCount": len(self.items),
            "calls": [
                call.to_document() if hasattr(call, "to_document") else call for call in self.calls
            ],
            "items": [item.to_document() for item in self.items],
            "deterministicAlignments": self.deterministic_alignments,
            "dispositionFlips": self.disposition_flips,
        }

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.to_document(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

    def write_calls_jsonl(self, path: Path) -> None:
        """Write one JSON object per line, appending nothing and creating no other file."""

        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as stream:
            for call in self.calls:
                document = call.to_document() if hasattr(call, "to_document") else call
                stream.write(json.dumps(document, ensure_ascii=False) + "\n")


def _index_items_by_kind(items: list[ProvenanceItem]) -> dict[str, dict[str, ProvenanceItem]]:
    by_kind: dict[str, dict[str, ProvenanceItem]] = {"entry": {}, "record": {}, "history": {}}
    for item in items:
        by_kind.setdefault(item.item_kind, {})[item.item_key.strip()] = item
    return by_kind


def _section_item_key(row: Any, kind: str) -> str:
    if not isinstance(row, dict):
        return ""
    if kind == "entry":
        return str(row.get("id") or "").strip()
    if kind == "record":
        return str(row.get("key") or row.get("id") or "").strip()
    return str(row.get("subject") or "").strip()


def _check_section_provenance(
    rows: Any,
    index: dict[str, ProvenanceItem],
    kind: str,
    logged_call_ids: set[str],
    missing: list[str],
) -> None:
    for row in rows:
        key = _section_item_key(row, kind)
        item = index.get(key)
        if item is None:
            missing.append(f"{kind}:{key or '<blank>'} has no provenance row")
            continue
        if item.phase.startswith("deterministic"):
            continue
        if item.source_call_id not in logged_call_ids:
            missing.append(
                f"{kind}:{key} names call {item.source_call_id}, which is not in the ledger"
            )
        if not item.prompt_sha256:
            missing.append(f"{kind}:{key} names no prompt digest")


def extract_dispositions(document: Mapping[str, Any]) -> dict[str, str]:
    """Map each stripped history subject to its stripped non-empty disposition."""

    found: dict[str, str] = {}
    for row in document.get("history") or ():
        if not isinstance(row, dict):
            continue
        subject = str(row.get("subject") or "").strip()
        disposition = str(row.get("disposition") or "").strip()
        if subject and disposition:
            found[subject] = disposition
    return found


def detect_unauthorized_disposition_flips(
    before: dict[str, Any],
    candidate: dict[str, Any],
    *,
    baseline_dispositions: Mapping[str, str] | None = None,
) -> list[tuple[str, str, str]]:
    """Every history subject whose disposition changed without a fresh judgment.

    Compares ``candidate`` against both ``before`` and any tracked ``baseline_dispositions``
    (catching multi-round ``changed -> removed -> moved`` bypasses and padded subjects).
    """

    expected = dict(baseline_dispositions or {})
    expected.update(extract_dispositions(before))
    after = extract_dispositions(candidate)
    flips: list[tuple[str, str, str]] = []
    for subject in sorted(expected):
        old_disposition = expected[subject]
        new_disposition = after.get(subject, "")
        if old_disposition and new_disposition and old_disposition != new_disposition:
            flips.append((subject, old_disposition, new_disposition))
    return flips


__all__ = [
    "DispositionFlipRecord",
    "ProvenanceItem",
    "ProvenanceLedger",
    "detect_unauthorized_disposition_flips",
    "extract_dispositions",
]
