"""Uniform WriteManifest and ValidationProblem extraction for memory_quality_check."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agents_remember.application.memory_quality.answer import _blocking_population
from agents_remember.models.curation_pipeline.contracts import (
    ValidationProblem,
    ValidationSection,
    WriteManifest,
)
from agents_remember.models.knowledge_files.documents import ONBOARDING_ROOT

_CARD = ("card", "citation", "anchor", "missing-onboarding", "stale-route-index")


def _sec(e: Mapping[str, Any]) -> ValidationSection:
    p = str(e.get("document") or e.get("path") or e.get("card") or "")
    r = str(e.get("code") or e.get("rule") or e.get("check") or "")
    if (
        p.startswith(f"{ONBOARDING_ROOT}/")
        or p.endswith("overview.index.json")
        or any(k in r for k in _CARD)
    ):
        return "card"
    if p.startswith("knowledge/history/") or "history" in r:
        return "history"
    return "records" if p.startswith("knowledge/") else "coherence" if "coherence" in r else "other"


def quality_write_manifest(resp: Mapping[str, Any]) -> WriteManifest:
    cb = resp.get("routeIndexCacheBuild")
    built = cb.get("builtIndexes") or () if isinstance(cb, Mapping) else ()
    w = tuple(dict.fromkeys(f"{ONBOARDING_ROOT}/{r}" for r in built if isinstance(r, str)))
    ext = [v for k in ("reportPath", "attestationPath") if isinstance(v := resp.get(k), str) and v]
    ext.extend(
        v
        for bk, fld in (("knowledgeWorklist", "path"), ("memoryCensus", "reportPath"))
        if isinstance(box := resp.get(bk), Mapping) and isinstance(v := box.get(fld), str) and v
    )
    return WriteManifest(written=w, external_written=tuple(dict.fromkeys(ext)))


def quality_validation_problems(resp: Mapping[str, Any]) -> tuple[ValidationProblem, ...]:
    out: list[ValidationProblem] = []
    for i, e in enumerate(_blocking_population(resp)):
        code = str(e.get("code") or e.get("check") or "quality-finding")
        tgt = e.get("document") or e.get("path") or e.get("place") or None
        fld = pl if (pl := e.get("place") or None) and pl != tgt else None
        msg = str(e.get("reason") or code)
        d = {"code": code, "where_section": _sec(e), "where_index": i, "where_field": fld}
        out.append(ValidationProblem.model_validate({**d, "target_id": tgt, "message": msg}))
    return tuple(out)


def attach_quality_contracts(resp: dict[str, object]) -> dict[str, object]:
    resp["writeManifest"] = quality_write_manifest(resp).to_dict()
    if probs := quality_validation_problems(resp):
        resp["validationProblems"] = [p.model_dump(mode="json", exclude_none=True) for p in probs]
    return resp
