"""Deterministic git-diff ground-truth facts for Stage 3 coherence judgments (0 regexes, 0 writes)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from agents_remember.errors import CuratorCoherenceError
from agents_remember.memory_quality.converted_cards import card_sidecar_path
from agents_remember.models.curation_pipeline.contracts import ValidationProblem
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH, ONBOARDING_ROOT
from agents_remember.worktrees.integration.closeout.curator_coherence_paths import (
    resolve_curator_evidence_ref,
)

from .. import config as _cfg
from ..draft import Row, git_run, sval

SourceStatus = Literal["added", "modified", "deleted", "unchanged"]
_SC1 = ("sidecar-only", "sidecar only", "only sidecar", "only the sidecar")
_SIDECAR_ONLY = (
    *_SC1,
    "markdown unchanged",
    "prose unchanged",
    "no markdown change",
    "no prose change",
)
_CARD_DELETED = ("card deleted", "card was deleted", "onboarding card deleted", "deleted card")
_NEGATION_PREFIXES = (
    "not ",
    "not a ",
    "not an ",
    "not just ",
    "not just a ",
    "not merely ",
    "not merely a ",
    "not simply ",
    "no longer ",
    "rather than ",
    "rather than a ",
    "instead of ",
    "instead of a ",
    "beyond ",
    "beyond a ",
    "more than ",
    "more than a ",
    "never ",
    "is not ",
    "is not a ",
    "isn't ",
    "isn't a ",
    "was not ",
    "was not a ",
    "wasn't ",
    "wasn't a ",
    "aren't ",
    "are not ",
)


@dataclass(frozen=True, slots=True)
class CoherenceTruthContext:
    code_base: str = ""
    memory_base: str = ""
    contract: Any = None
    task_doc_rel: str = ""


@dataclass(frozen=True, slots=True)
class CoherenceCandidateTruth:
    source_file: str
    onboarding_file: str
    card_rel: str
    sidecar_rel: str
    source_exists: bool
    source_status: SourceStatus
    card_md_exists: bool
    card_md_changed: bool
    sidecar_exists: bool
    sidecar_changed: bool
    prose_changed: bool
    card_deleted: bool
    fallback_evidence_ref: str | None = None

    def to_prompt_facts(self) -> Row:
        f: Row = {"source_exists": self.source_exists, "source_status": self.source_status}
        f |= {"card_md_exists": self.card_md_exists, "prose_changed": self.prose_changed}
        f |= {"sidecar_changed": self.sidecar_changed, "card_deleted": self.card_deleted}
        if self.fallback_evidence_ref:
            f["fallback_evidence_ref"] = self.fallback_evidence_ref
        return f


def _git_name_status(repo: Path, base_ref: str) -> dict[str, str]:
    if not repo.is_dir() or not (repo / ".git").exists():
        return {}
    ref = base_ref.strip() or "HEAD"
    p = git_run(repo, "diff", "--name-status", "-z", "--no-renames", ref)
    if p.returncode != 0:
        err = (p.stderr or p.stdout).decode("utf-8", errors="replace").strip()[:300]
        _cfg.abort(
            _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"coherence ground-truth git diff failed on {repo.name} ({ref}): {err}",
        )
    st: dict[str, str] = {}
    if p.stdout:
        toks = p.stdout.decode("utf-8", errors="replace").split("\0")
        for i in range(0, len(toks) - 1, 2):
            if toks[i].strip() and toks[i + 1].strip():
                st[toks[i + 1].strip()] = toks[i].strip()[:1]
    u = git_run(repo, "ls-files", "--others", "--exclude-standard", "-z")
    if u.returncode != 0:
        err = (u.stderr or u.stdout).decode("utf-8", errors="replace").strip()[:300]
        _cfg.abort(
            _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"coherence ground-truth git ls-files failed on {repo.name}: {err}",
        )
    if u.stdout:
        for rel in u.stdout.decode("utf-8", errors="replace").split("\0"):
            if rel.strip():
                st.setdefault(rel.strip(), "A")
    return st


def _map_status(code: str | None, *, exists: bool) -> SourceStatus:
    if code == "D" or (code is None and not exists):
        return "deleted"
    if code == "A":
        return "added"
    return "modified" if code in ("M", "T", "R", "C") else "unchanged"


def _source_exists_and_status(
    code_root: Path, src: str, cdiff: Mapping[str, str]
) -> tuple[bool, SourceStatus]:
    if not src:
        return False, "deleted"
    if src == ".":
        exists = code_root.is_dir()
        return exists, ("modified" if cdiff else "unchanged") if exists else "deleted"
    target = code_root / src
    if target.is_dir():
        pfx = f"{src.rstrip('/')}/"
        has_chg = any(p == src or p.startswith(pfx) for p in cdiff)
        return True, "modified" if has_chg else "unchanged"
    exists = target.is_file()
    return exists, _map_status(cdiff.get(src), exists=exists)


def _candidate_fallback_ref(
    memory_root: Path, card_rel: str, ctx: CoherenceTruthContext
) -> str | None:
    probes: list[str] = []
    cur = PurePosixPath(card_rel.removeprefix(f"{ONBOARDING_ROOT}/")).parent
    while str(cur) not in ("", "."):
        probes.append(f"memory:{ONBOARDING_ROOT}/{cur.as_posix()}/overview.md")
        cur = cur.parent
    probes.extend((f"memory:{ONBOARDING_ROOT}/overview.md", f"memory:{LAYOUT_MARKER_PATH}"))
    if td := ctx.task_doc_rel.strip():
        probes.append(f"task:{td}")
    for ref in probes:
        if ctx.contract is not None:
            try:
                resolve_curator_evidence_ref(ctx.contract, ref)
                return ref
            except CuratorCoherenceError:
                continue
        if ref.startswith("memory:") and (memory_root / ref[7:]).is_file():
            return ref
    return None


def collect_coherence_truth(
    code_root: Path,
    memory_root: Path,
    candidates: Sequence[Mapping[str, Any]],
    ctx: CoherenceTruthContext | None = None,
) -> dict[tuple[str, str], CoherenceCandidateTruth]:
    c = ctx or CoherenceTruthContext()
    cdiff = _git_name_status(code_root, c.code_base)
    mdiff = _git_name_status(memory_root, c.memory_base)
    out: dict[tuple[str, str], CoherenceCandidateTruth] = {}
    for cand in candidates:
        src = sval(cand, "sourceFile").lstrip("/")
        onb = sval(cand, "onboardingFile").lstrip("/")
        if not src and not onb:
            continue
        crel = onb if onb.startswith(f"{ONBOARDING_ROOT}/") else f"{ONBOARDING_ROOT}/{onb}"
        sc_rel = card_sidecar_path(crel)
        sex, st = _source_exists_and_status(code_root, src, cdiff)
        cex, sc_ex = (memory_root / crel).is_file(), (memory_root / sc_rel).is_file()
        fb = None if (sex or cex) else _candidate_fallback_ref(memory_root, crel, c)
        chg = crel in mdiff
        out[(src, onb)] = CoherenceCandidateTruth(
            src, onb, crel, sc_rel, sex, st, cex, chg, sc_ex, sc_rel in mdiff, chg, not cex, fb
        )
    return out


def _has_unnegated_claim(text: str, phrases: Sequence[str]) -> bool:
    for phrase in phrases:
        start = 0
        while (idx := text.find(phrase, start)) != -1:
            prefix = text[max(0, idx - 24) : idx].rstrip("\"'`(")
            if not any(prefix.endswith(neg) for neg in _NEGATION_PREFIXES):
                return True
            start = idx + len(phrase)
    return False


def detect_coherence_truth_contradictions(
    judgment: Mapping[str, Any], truth: CoherenceCandidateTruth
) -> list[ValidationProblem]:
    probs: list[ValidationProblem] = []
    rat, ev = sval(judgment, "rationale").lower(), sval(judgment, "evidenceRef")

    def _p(code: str, fld: str, msg: str) -> None:
        tid = truth.onboarding_file
        probs.append(
            ValidationProblem(
                code=code, where_section="coherence", where_field=fld, target_id=tid, message=msg
            )
        )

    if truth.prose_changed and _has_unnegated_claim(rat, _SIDECAR_ONLY):
        _p("coherence_sidecar_only_contradiction", "rationale", f"{truth.card_rel} prose changed")
    if truth.card_md_exists and _has_unnegated_claim(rat, _CARD_DELETED):
        _p("coherence_deleted_card_contradiction", "rationale", f"{truth.card_rel} exists on disk")
    deleted_pair = truth.card_deleted and not truth.source_exists
    if deleted_pair and ev in (f"code:{truth.source_file}", f"memory:{truth.card_rel}"):
        hint = f" (use {truth.fallback_evidence_ref})" if truth.fallback_evidence_ref else ""
        _p("coherence_deleted_evidence_ref", "evidenceRef", f"deleted source & card{hint}")
    return probs
