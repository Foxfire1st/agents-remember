"""Deterministic git-diff ground-truth facts for Stage 3 coherence judgments (0 regexes, 0 writes)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from agents_remember.errors import CuratorCoherenceError
from agents_remember.memory_quality.converted_cards import card_sidecar_path
from agents_remember.memory_quality.integrity.onboarding_drift_check.entities import (
    CensusEntityRow,
    parse_entity_census_rows,
)
from agents_remember.models.curation_pipeline.contracts import ValidationProblem
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH, ONBOARDING_ROOT
from agents_remember.worktrees.integration.closeout.curator_coherence_paths import (
    resolve_curator_evidence_ref,
)

from .. import config as _cfg
from ..draft import Row, git_run, sval

SourceStatus = Literal["added", "modified", "deleted", "unchanged"]
_MAX_DIFF_EXCERPT_CHARS = 1_600
_MAX_ROUTE_SOURCES = 50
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
    "not only ",
    "not just ",
    "not just a ",
    "not merely ",
    "not merely a ",
    "not simply ",
    "no longer ",
    "no longer a ",
    "no longer an ",
    "non-",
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
    file_diffs: Mapping[str, str] = field(default_factory=dict)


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
    classification: str = ""
    card_action: SourceStatus = "unchanged"
    fallback_evidence_changed: bool = False
    is_entity_row: bool = False
    entity_row_present: bool = False
    entity_backing_sources: tuple[str, ...] = ()
    existing_backing_sources: tuple[str, ...] = ()
    missing_backing_sources: tuple[str, ...] = ()
    changed_backing_sources: Mapping[str, str] = field(default_factory=dict)
    changed_route_sources: Mapping[str, str] = field(default_factory=dict)
    changed_route_sources_total: int = 0
    source_diff_excerpt: str = ""

    def to_prompt_facts(self) -> Row:
        f: Row = {
            "source_exists": self.source_exists,
            "source_status": self.source_status,
            "card_md_exists": self.card_md_exists,
            "card_action": self.card_action,
            "prose_changed": self.prose_changed,
            "sidecar_changed": self.sidecar_changed,
            "card_deleted": self.card_deleted,
        }
        if self.classification:
            f["classification"] = self.classification
        if self.is_entity_row:
            f["entity_row_present"] = self.entity_row_present
            f["entity_backing_sources"] = list(self.entity_backing_sources)
            f["existing_backing_sources"] = list(self.existing_backing_sources)
            f["changed_backing_sources"] = dict(self.changed_backing_sources)
            f["missing_backing_sources"] = list(self.missing_backing_sources)
        if self.classification == "route-overview" or self.changed_route_sources:
            f["changed_route_sources"] = dict(self.changed_route_sources)
            if self.changed_route_sources_total > len(self.changed_route_sources):
                f["changed_route_sources_total"] = self.changed_route_sources_total
        if self.fallback_evidence_ref:
            f["fallback_evidence_ref"] = self.fallback_evidence_ref
            f["fallback_evidence_changed"] = self.fallback_evidence_changed
        elif self.card_deleted:
            f["fallback_evidence_changed"] = self.fallback_evidence_changed
        if self.source_diff_excerpt:
            f["source_diff_excerpt"] = self.source_diff_excerpt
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


def _bare_hunk_header(line: str) -> str:
    end = line.find(" @@", 3)
    return line[: end + 3] if end != -1 else line


def _extract_changed_diff_lines(diff: str) -> list[str]:
    """Keep only bare hunk range headers and actual '+'/'-' lines (0 context/header text)."""
    out: list[str] = []
    in_hunk = False
    for raw in diff.splitlines():
        if raw.startswith("@@ "):
            in_hunk = True
            out.append(_bare_hunk_header(raw))
        elif not in_hunk or raw.startswith(("+++ ", "--- ")):
            continue
        elif raw.startswith(("+", "-")):
            out.append(raw)
    return out


def _route_changed_sources(
    code_root: Path, src: str, cdiff: Mapping[str, str], *, limit: int = _MAX_ROUTE_SOURCES
) -> tuple[dict[str, str], int]:
    """Exact sorted changed code files under directory route ``src`` (or ``.`` for repo root)."""
    pfx = "" if src == "." else f"{src.rstrip('/')}/"
    matched = [
        (p, _map_status(cdiff.get(p), exists=(code_root / p).is_file()))
        for p in sorted(cdiff)
        if src in (".", p) or p.startswith(pfx)
    ]
    return dict(matched[:limit]), len(matched)


def _clip_first_line(line: str, budget: int) -> str:
    ws = line.rfind(" ", 0, budget)
    return (line[: ws if ws > 20 else budget]).rstrip() + " [line truncated]"


def _fit_diff_stream(stream: Sequence[str], limit: int) -> str:
    total_changed = sum(1 for ln in stream if ln.startswith(("+", "-")))
    kept: list[str] = []
    used = shown_changed = 0
    reserve = 48
    for idx, line in enumerate(stream):
        is_chg = line.startswith(("+", "-"))
        rem_after = total_changed - shown_changed - (1 if is_chg else 0)
        budget = limit if rem_after == 0 and idx == len(stream) - 1 else max(0, limit - reserve)
        if used + (1 if kept else 0) + len(line) > budget:
            if not kept and limit > reserve:
                kept.append(_clip_first_line(line, max(1, limit - reserve)))
                shown_changed += 1 if is_chg else 0
            break
        used += (1 if kept else 0) + len(line)
        kept.append(line)
        shown_changed += 1 if is_chg else 0
    while kept and kept[-1].startswith(("@@ ", "--- ")):
        kept.pop()
    if (omitted := max(0, total_changed - shown_changed)) > 0:
        kept.append(f"... (+{omitted} more changed line(s) omitted)")
    return "\n".join(kept)


def _bound_diff_excerpt(
    file_diffs: Mapping[str, str],
    paths: Sequence[str],
    *,
    limit: int = _MAX_DIFF_EXCERPT_CHARS,
) -> str:
    blocks = [
        (p, lines) for p in paths if (lines := _extract_changed_diff_lines(file_diffs.get(p) or ""))
    ]
    if not blocks:
        return ""
    stream: list[str] = []
    multi = len(blocks) > 1
    for p, lines in blocks:
        if multi:
            stream.append(f"--- {p} ---")
        stream.extend(lines)
    return _fit_diff_stream(stream, limit)


def _parse_entity_file_text(text: str) -> dict[str, CensusEntityRow]:
    try:
        rows = parse_entity_census_rows(text)
    except ValueError:
        return {}
    return {row.key: row for row in rows}


def _load_entity_rows(
    memory_root: Path,
    crel: str,
    memory_base: str,
    cache: dict[tuple[str, bool], dict[str, CensusEntityRow]],
    *,
    from_base: bool,
) -> dict[str, CensusEntityRow]:
    key = (crel, from_base)
    if key in cache:
        return cache[key]
    if not from_base:
        path = memory_root / crel
        rows = _parse_entity_file_text(path.read_text(encoding="utf-8")) if path.is_file() else {}
    elif (memory_root / ".git").exists():
        ref = memory_base.strip() or "HEAD"
        proc = git_run(memory_root, "show", f"{ref}:{crel}")
        rows = (
            _parse_entity_file_text(proc.stdout.decode("utf-8", errors="replace"))
            if proc.returncode == 0
            else {}
        )
    else:
        rows = {}
    cache[key] = rows
    return rows


@dataclass(frozen=True, slots=True)
class _EntityTruthEnv:
    code_root: Path
    memory_root: Path
    cdiff: Mapping[str, str]
    ctx: CoherenceTruthContext
    cache: dict[tuple[str, bool], dict[str, CensusEntityRow]]


def _entity_backing_truth(
    env: _EntityTruthEnv, crel: str, entity_name: str
) -> tuple[
    bool,
    SourceStatus,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    dict[str, str],
    tuple[str, ...],
]:
    cur_rows = _load_entity_rows(
        env.memory_root, crel, env.ctx.memory_base, env.cache, from_base=False
    )
    row = cur_rows.get(entity_name)
    present = row is not None
    if row is None:
        base_rows = _load_entity_rows(
            env.memory_root, crel, env.ctx.memory_base, env.cache, from_base=True
        )
        row = base_rows.get(entity_name)
    backing = tuple(p.strip().lstrip("/") for p in (row.evidence_paths if row else ()) if p.strip())
    existing: list[str] = []
    missing: list[str] = []
    changed: dict[str, str] = {}
    for bp in backing:
        ex, bst = _source_exists_and_status(env.code_root, bp, env.cdiff)
        if ex:
            existing.append(bp)
        else:
            missing.append(bp)
        dir_chg = (env.code_root / bp).is_dir() and bst == "modified"
        if bp in env.cdiff or dir_chg:
            changed[bp] = bst
    sex = bool(existing)
    if not present and not existing:
        st: SourceStatus = "deleted"
    elif changed:
        st = "modified"
    else:
        st = "unchanged"
    diff_paths = tuple(p for p in sorted(backing) if p in env.ctx.file_diffs)
    return sex, st, present, backing, tuple(existing), tuple(missing), changed, diff_paths


def collect_coherence_truth(
    code_root: Path,
    memory_root: Path,
    candidates: Sequence[Mapping[str, Any]],
    ctx: CoherenceTruthContext | None = None,
) -> dict[tuple[str, str], CoherenceCandidateTruth]:
    c = ctx or CoherenceTruthContext()
    cdiff = _git_name_status(code_root, c.code_base)
    mdiff = _git_name_status(memory_root, c.memory_base)
    ent_env = _EntityTruthEnv(code_root, memory_root, cdiff, c, {})
    out: dict[tuple[str, str], CoherenceCandidateTruth] = {}
    for cand in candidates:
        src = sval(cand, "sourceFile").lstrip("/")
        onb = sval(cand, "onboardingFile").lstrip("/")
        if not src and not onb:
            continue
        cls = sval(cand, "classification")
        crel = onb if onb.startswith(f"{ONBOARDING_ROOT}/") else f"{ONBOARDING_ROOT}/{onb}"
        sc_rel = card_sidecar_path(crel)
        is_ent = cls == "entity-row" or src.startswith("entity:")
        eff_cls = cls or ("entity-row" if is_ent else "")
        route_srcs: dict[str, str] = {}
        route_total = 0
        if is_ent:
            sex, st, ent_pres, backing, existing, missing, changed, diff_paths = (
                _entity_backing_truth(ent_env, crel, src.removeprefix("entity:"))
            )
        else:
            sex, st = _source_exists_and_status(code_root, src, cdiff)
            ent_pres, backing, existing, missing, changed = False, (), (), (), {}
            if eff_cls == "route-overview" or src == "." or (code_root / src).is_dir():
                route_srcs, route_total = _route_changed_sources(code_root, src, cdiff)
            diff_paths = (src,) if src in c.file_diffs else ()
        cex, sc_ex = (memory_root / crel).is_file(), (memory_root / sc_rel).is_file()
        card_act = _map_status(mdiff.get(crel), exists=cex)
        fb = None if (sex or cex) else _candidate_fallback_ref(memory_root, crel, c)
        fb_chg = bool(fb and fb.startswith("memory:") and fb[7:] in mdiff)
        chg = crel in mdiff
        excerpt = _bound_diff_excerpt(c.file_diffs, diff_paths)
        out[(src, onb)] = CoherenceCandidateTruth(
            src,
            onb,
            crel,
            sc_rel,
            sex,
            st,
            cex,
            chg,
            sc_ex,
            sc_rel in mdiff,
            chg and cex,
            not cex,
            fb,
            classification=eff_cls,
            card_action=card_act,
            fallback_evidence_changed=fb_chg,
            is_entity_row=is_ent,
            entity_row_present=ent_pres,
            entity_backing_sources=backing,
            existing_backing_sources=existing,
            missing_backing_sources=missing,
            changed_backing_sources=changed,
            changed_route_sources=route_srcs,
            changed_route_sources_total=route_total,
            source_diff_excerpt=excerpt,
        )
    return out


def _first_unnegated_claim(text: str, phrases: Sequence[str]) -> str | None:
    for phrase in phrases:
        start = 0
        while (idx := text.find(phrase, start)) != -1:
            prefix = text[max(0, idx - 24) : idx].rstrip("\"'`(")
            if not any(prefix.endswith(neg) for neg in _NEGATION_PREFIXES):
                return phrase
            start = idx + len(phrase)
    return None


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

    if truth.prose_changed and (hit := _first_unnegated_claim(rat, _SIDECAR_ONLY)):
        msg = (
            f"{truth.card_rel} prose changed (prose_changed=true); "
            f"rewrite rationale describing the prose update WITHOUT the phrase {hit!r}"
        )
        _p("coherence_sidecar_only_contradiction", "rationale", msg)
    if truth.card_md_exists and (hit := _first_unnegated_claim(rat, _CARD_DELETED)):
        msg = (
            f"{truth.card_rel} exists on disk (card_md_exists=true); "
            f"rewrite rationale WITHOUT the phrase {hit!r}"
        )
        _p("coherence_deleted_card_contradiction", "rationale", msg)
    deleted_pair = truth.card_deleted and not truth.source_exists
    if deleted_pair and ev in (f"code:{truth.source_file}", f"memory:{truth.card_rel}"):
        hint = f" (use {truth.fallback_evidence_ref})" if truth.fallback_evidence_ref else ""
        _p("coherence_deleted_evidence_ref", "evidenceRef", f"deleted source & card{hint}")
    return probs
