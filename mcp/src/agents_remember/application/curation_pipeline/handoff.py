"""The in-memory handoff draft every phase mutates."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from .config import STRICT_HANDOFF_KEYS


@dataclass
class HandoffDraft:
    """Mutable working handoff accumulated across the phases."""

    entries: list[dict[str, Any]] = field(default_factory=list)
    records: list[dict[str, Any]] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)

    def to_strict_dict(self) -> dict[str, Any]:
        """Emit the canonical handoff with exactly ``entries``, ``records`` and ``history``."""

        raw: dict[str, Any] = {
            "entries": copy.deepcopy(self.entries),
            "records": copy.deepcopy(self.records),
            "history": copy.deepcopy(self.history),
        }
        assert tuple(raw.keys()) == STRICT_HANDOFF_KEYS
        return raw

    def upsert_entry(self, entry: dict[str, Any]) -> None:
        entry_id = str(entry.get("id") or "").strip()
        if entry_id:
            entry = {**entry, "id": entry_id}
        for index, existing in enumerate(self.entries):
            if entry_id and str(existing.get("id") or "").strip() == entry_id:
                self.entries[index] = entry
                return
        self.entries.append(entry)

    def remove_entry(self, entry_id: str) -> None:
        cleaned = entry_id.strip()
        if not cleaned:
            return
        self.entries = [
            entry for entry in self.entries if str(entry.get("id") or "").strip() != cleaned
        ]

    def upsert_record(self, record: dict[str, Any]) -> None:
        key = str(record.get("key") or "").strip()
        record_id = str(record.get("id") or "").strip()
        normalized = dict(record)
        if key:
            normalized["key"] = key
        if record_id:
            normalized["id"] = record_id
        for index, existing in enumerate(self.records):
            existing_key = str(existing.get("key") or "").strip()
            existing_id = str(existing.get("id") or "").strip()
            same = (bool(key) and existing_key == key) or (
                bool(record_id) and existing_id == record_id
            )
            if same:
                self.records[index] = normalized
                return
        self.records.append(normalized)

    def remove_record(self, record_key_or_id: str) -> None:
        cleaned = record_key_or_id.strip()
        if not cleaned:
            return
        self.records = [
            record
            for record in self.records
            if str(record.get("key") or "").strip() != cleaned
            and str(record.get("id") or "").strip() != cleaned
        ]

    def upsert_history(self, row: dict[str, Any]) -> None:
        subject = str(row.get("subject") or "").strip()
        if subject:
            row = {**row, "subject": subject}
        for index, existing in enumerate(self.history):
            if subject and str(existing.get("subject") or "").strip() == subject:
                self.history[index] = row
                return
        self.history.append(row)

    def remove_history(self, subject: str) -> None:
        cleaned = subject.strip()
        if not cleaned:
            return
        self.history = [
            row for row in self.history if str(row.get("subject") or "").strip() != cleaned
        ]
