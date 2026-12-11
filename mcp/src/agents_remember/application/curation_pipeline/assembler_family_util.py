"""Provenance lookup shared by the family route sync."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .provenance import ProvenanceLedger


def _trigger_provenance(
    provenance: ProvenanceLedger | None, family_id: str, valid: list[tuple[str, str, str]]
) -> tuple[str, str, list[str]]:
    if provenance is None:
        return "deterministic-route-sync", "deterministic-route-sync", []
    entry_prov = {
        item.item_key: (item.source_call_id, item.prompt_sha256)
        for item in provenance.items
        if item.item_kind == "entry"
    }
    history_prov = {
        item.item_key: (item.source_call_id, item.prompt_sha256)
        for item in provenance.items
        if item.item_kind == "history"
    }
    for entry_id in sorted({entry for _, entry, _ in valid}):
        if entry_id in entry_prov:
            source_call, source_prompt = entry_prov[entry_id]
            parents: list[str] = []
            family_call = history_prov.get(family_id)
            if family_call and family_call[0] != source_call:
                parents.append(family_call[0])
            return source_call, source_prompt, parents
    if family_id in history_prov:
        return history_prov[family_id][0], history_prov[family_id][1], []
    return "", "", []


def _read_family(path: Path) -> dict[str, Any] | None:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return document if isinstance(document, dict) else None


def _guard_retained(provenance: ProvenanceLedger | None) -> set[tuple[str, str]]:
    retained: set[tuple[str, str]] = set()
    if provenance is None:
        return retained
    for event in provenance.deterministic_alignments:
        if (
            not isinstance(event, dict)
            or event.get("kind") != "phase4_missing_record_guard_reclassify_alignment"
        ):
            continue
        subject = str(event.get("subject") or "").strip()
        for row in event.get("retained_entries") or ():
            if isinstance(row, dict):
                entry_id = str(row.get("entry_id") or "").strip()
                if subject and entry_id:
                    retained.add((subject, entry_id))
    return retained
