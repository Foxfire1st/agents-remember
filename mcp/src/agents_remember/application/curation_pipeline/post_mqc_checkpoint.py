"""Durable cross-process post-MQC checkpoint and live-tree drift verification."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from agents_remember.kernel.atomic_write import atomic_write_bytes
from agents_remember.models.curation_pipeline.contracts import RepairDirective
from agents_remember.worktrees.modules.git import worktree_candidate_tree

from . import config as _cfg
from . import draft as _d
from .lease import defer_sigterm_during_commit, shield_sigterm
from .stage0.prep import Stage0State
from .stage1.cards import Stage1Result
from .stage2.knowledge import Stage2Result
from .stage3.rejudge_context import merge_checkpoint_cover_maps

CHECKPOINT_SCHEMA = "ar-curation-post-mqc-checkpoint/v1"
CHECKPOINT_FILENAME = "post_mqc_checkpoint.json"
CHECKPOINT_REFS_FILENAME = "checkpoint_refs.json"


def _pairs(spec: str) -> tuple[tuple[str, str], ...]:
    return tuple((p[0], p[1]) for tok in spec.split() if len(p := tok.split(":")) == 2)


_TOP = _pairs(
    "round_num:round run_id:runId leaf_id:leafId task_doc_rel:taskDocRel base_commit:baseCommit "
    "memory_base_commit:memoryBaseCommit "
    "receipt_request_id:receiptRequestId receipt_agent_id:receiptAgentId "
    "contract_path:contractPath code_root:codeRoot memory_root:memoryRoot code_tree_id:codeTreeId "
    "memory_tree_id:memoryTreeId changed_files:changedFiles verified_test_nodeids:verifiedTestNodeids "
    "invariant_outcomes:invariantOutcomes edited_cards:editedCards same_file_entry_ids:sameFileEntryIds "
    "handoff_draft:handoffDraft baseline_dispositions:baselineDispositions stage_summaries:stageSummaries "
    "allocator_state:allocatorState"
)
_REFS = _pairs(
    "file_diffs:fileDiffs stored_base_by_id:storedBaseById invariant_catalog:invariantCatalog "
    "linked_paths_by_inv:linkedPathsByInv owned_entry_ids_by_inv:ownedEntryIdsByInv "
    "required_cover_ids_by_inv:requiredCoverIdsByInv deleted_dependent_docs:deletedDependentDocs "
    "shared_prefix:sharedPrefix shared_diff_files:sharedDiffFiles "
    "shared_has_verified_tests:sharedHasVerifiedTests"
)
_PROVS = _pairs(
    "started_at:startedAt provenance_items:items deterministic_alignments:deterministicAlignments "
    "disposition_flips:dispositionFlips logged_call_ids:loggedCallIds"
)


@dataclass(frozen=True, slots=True)
class PostMqcCheckpoint:
    round_num: int
    run_id: str
    leaf_id: str
    task_doc_rel: str
    base_commit: str
    contract_path: str
    code_root: str
    memory_root: str
    code_tree_id: str
    memory_tree_id: str
    changed_files: list[str]
    file_diffs: dict[str, str]
    verified_test_nodeids: dict[str, list[str]]
    stored_base_by_id: dict[str, _d.Row]
    invariant_outcomes: dict[str, _d.Row]
    invariant_catalog: _d.Row
    edited_cards: list[str]
    same_file_entry_ids: list[str]
    handoff_draft: _d.Row
    baseline_dispositions: dict[str, str]
    provenance_items: list[_d.Row]
    deterministic_alignments: list[_d.Row]
    disposition_flips: list[_d.Row]
    logged_call_ids: list[str]
    started_at: str
    stage_summaries: _d.Row = field(default_factory=dict)
    linked_paths_by_inv: dict[str, list[str]] = field(default_factory=dict)
    owned_entry_ids_by_inv: dict[str, list[str]] = field(default_factory=dict)
    required_cover_ids_by_inv: dict[str, list[str]] = field(default_factory=dict)
    deleted_dependent_docs: dict[str, str] = field(default_factory=dict)
    allocator_state: _d.Row = field(default_factory=dict)
    shared_prefix: str = ""
    shared_diff_files: list[str] = field(default_factory=list)
    shared_has_verified_tests: bool = False
    memory_base_commit: str = ""
    receipt_request_id: str = ""
    receipt_agent_id: str = ""


@dataclass(frozen=True, slots=True)
class CheckpointBuildInputs:
    round_num: int
    run_id: str
    contract_path: Path
    code_root: Path
    memory_root: Path
    stage0: Stage0State
    stage1: Stage1Result
    stage2: Stage2Result
    draft: _d.HandoffDraft
    provenance: _d.ProvenanceLedger
    logged_call_ids: Sequence[str]
    stage_summaries: Mapping[str, Any] = field(default_factory=dict)
    code_tree_id: str | None = None
    memory_tree_id: str | None = None
    allocator_state: Mapping[str, Any] = field(default_factory=dict)
    receipt_request_id: str = ""
    receipt_agent_id: str = ""


@dataclass(frozen=True, slots=True)
class EnvCheckpointMeta:
    round_num: int
    logged_ids: Sequence[str]
    summaries: Mapping[str, Any]
    mem_tree: str | None = None
    allocator_state: Mapping[str, Any] = field(default_factory=dict)
    receipt_request_id: str = ""
    receipt_agent_id: str = ""


@dataclass(frozen=True, slots=True)
class CheckpointIdentityExpectation:
    """Authoritative live identity bindings that a loaded checkpoint must satisfy."""

    leaf_id: str
    contract_path: Path
    expected_prior_round: int
    task_doc_rel: str = ""
    receipt_request_id: str = ""
    receipt_agent_id: str = ""


@dataclass(frozen=True, slots=True)
class StagedCheckpointBytes:
    """Pre-serialized checkpoint and refs byte payloads verified before disk writes."""

    refs_path: Path
    refs_bytes: bytes
    refs_sha256: str
    ckpt_path: Path
    ckpt_bytes: bytes
    ckpt_sha256: str


def capture_live_tree(root: Path) -> str:
    if not root.is_dir() or not (root / ".git").exists():
        _cfg.abort(_cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"non-Git directory {root}")
    try:
        with TemporaryDirectory(prefix="ar-checkpoint-tree-") as tmp:
            return worktree_candidate_tree(root, Path(tmp) / "index")
    except Exception as err:
        _cfg.abort(_cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"tree capture failed: {err}")


def _extract_linked_paths(s2: Stage2Result, bundle: Mapping[str, Any]) -> dict[str, list[str]]:
    raw_lp = getattr(s2, "linked_paths_by_inv", None) or {}
    out: dict[str, set[str]] = {k: set(v) for k, v in raw_lp.items() if k and v}
    for li in _d.as_maps(bundle.get("linkedItems")):
        if iid := _d.sval(li, "invariantId"):
            ps = {p for e in _d.as_maps(li.get("anchors")) if (p := _d.sval(e, "path"))} | {
                p for h in _d.as_maps(li.get("hunks")) if (p := _d.sval(h, "path"))
            }
            if ps:
                out.setdefault(iid, set()).update(ps)
    for wl in _d.as_maps(_d.as_map(bundle.get("obligations")).get("worklistItems")):
        if wl.get("kind") in ("touched_invariant", "stale_invariant") and (
            iid := _d.sval(wl, "subject")
        ):
            f = _d.as_map(wl.get("facts"))
            es = _d.as_maps(f.get("entries") or f.get("covers"))
            if ps := {p for e in es if (p := _d.sval(e, "path"))}:
                out.setdefault(iid, set()).update(ps)
    return {k: sorted(v) for k, v in sorted(out.items())}


def build_post_mqc_checkpoint(inp: CheckpointBuildInputs) -> PostMqcCheckpoint:
    s0, s1, s2, p = inp.stage0, inp.stage1, inp.stage2, inp.provenance
    bundle = s1.post_stage1_bundle or s0.bundle
    rc = bundle.get("invariantCatalog")
    ct = inp.code_tree_id or capture_live_tree(inp.code_root)
    mt = inp.memory_tree_id or capture_live_tree(inp.memory_root)
    r: _d.Row = {"round_num": inp.round_num, "run_id": inp.run_id, "leaf_id": s0.leaf_id}
    r |= {"task_doc_rel": s0.task_doc_rel_str, "base_commit": s0.base_commit}
    r |= {"contract_path": inp.contract_path.resolve().as_posix()}
    r |= {"code_root": inp.code_root.resolve().as_posix()}
    r |= {"memory_root": inp.memory_root.resolve().as_posix()}
    r |= {"code_tree_id": ct, "memory_tree_id": mt, "changed_files": list(s0.changed_files)}
    r |= {"file_diffs": dict(s0.file_diffs), "edited_cards": list(s1.edited_cards)}
    r["verified_test_nodeids"] = {k: list(v) for k, v in s0.verified_test_nodeids.items()}
    r["stored_base_by_id"] = copy.deepcopy(s2.stored_base_by_id)
    r["invariant_outcomes"] = copy.deepcopy(s2.invariant_outcomes)
    r["invariant_catalog"] = copy.deepcopy(dict(rc)) if isinstance(rc, Mapping) else {}
    r["same_file_entry_ids"] = sorted(s2.same_file_entry_ids)
    r["handoff_draft"] = inp.draft.to_strict_dict()
    r["baseline_dispositions"] = dict(p.baseline_dispositions)
    r["provenance_items"] = [i.to_document() for i in p.items]
    r["deterministic_alignments"] = copy.deepcopy(p.deterministic_alignments)
    r["disposition_flips"] = copy.deepcopy(p.disposition_flips)
    r["logged_call_ids"] = sorted({c for c in inp.logged_call_ids if c})
    r |= {"started_at": p.started_at, "stage_summaries": dict(inp.stage_summaries)}
    r["linked_paths_by_inv"] = _extract_linked_paths(s2, bundle)
    r["owned_entry_ids_by_inv"], r["required_cover_ids_by_inv"] = merge_checkpoint_cover_maps(
        s2, bundle, memory_root=inp.memory_root
    )
    r["deleted_dependent_docs"] = dict(getattr(s2, "deleted_dependent_docs_by_id", None) or {})
    r["allocator_state"] = copy.deepcopy(dict(inp.allocator_state))
    r["shared_prefix"] = str(getattr(s0, "shared_prefix", "") or "")
    r["shared_diff_files"] = sorted(getattr(s0, "shared_diff_files", ()) or ())
    r["shared_has_verified_tests"] = bool(getattr(s0, "shared_has_verified_tests", False))
    gm = _d.as_map(bundle.get("gitMeta")) or _d.as_map(s0.bundle.get("gitMeta"))
    r["memory_base_commit"] = _d.sval(gm, "memoryBaseTree") or _d.sval(gm, "memoryBaseCommit")
    r["receipt_request_id"] = inp.receipt_request_id.strip()
    r["receipt_agent_id"] = inp.receipt_agent_id.strip()
    return PostMqcCheckpoint(**r)


def _dump(doc: Mapping[str, Any]) -> bytes:
    return (json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()


def stage_post_mqc_checkpoint(out_dir: Path, ckpt: PostMqcCheckpoint) -> StagedCheckpointBytes:
    """Serialize and hash both checkpoint files in memory before touching disk."""
    refs_b = _dump({jk: getattr(ckpt, a) for a, jk in _REFS})
    refs_p = out_dir / CHECKPOINT_REFS_FILENAME
    sha = hashlib.sha256(refs_b).hexdigest()
    rmeta = {
        "path": refs_p.resolve().as_posix(),
        "filename": CHECKPOINT_REFS_FILENAME,
        "sha256": sha,
    }
    doc = {"schema": CHECKPOINT_SCHEMA, **{jk: getattr(ckpt, a) for a, jk in _TOP}}
    doc |= {"provenance": {jk: getattr(ckpt, a) for a, jk in _PROVS}, "refs": rmeta}
    ckpt_p = out_dir / CHECKPOINT_FILENAME
    ckpt_b = _dump(doc)
    return StagedCheckpointBytes(
        refs_p, refs_b, sha, ckpt_p, ckpt_b, hashlib.sha256(ckpt_b).hexdigest()
    )


def write_post_mqc_checkpoint(out_dir: Path, ckpt: PostMqcCheckpoint) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    staged = stage_post_mqc_checkpoint(out_dir, ckpt)
    prior_refs = staged.refs_path.read_bytes() if staged.refs_path.is_file() else None
    prior_ckpt = staged.ckpt_path.read_bytes() if staged.ckpt_path.is_file() else None
    with defer_sigterm_during_commit(allow_already_received=True), shield_sigterm():
        try:
            atomic_write_bytes(staged.refs_path, staged.refs_bytes)
            atomic_write_bytes(staged.ckpt_path, staged.ckpt_bytes)
            if (
                not staged.ckpt_path.is_file()
                or not staged.refs_path.is_file()
                or hashlib.sha256(staged.refs_path.read_bytes()).hexdigest() != staged.refs_sha256
                or hashlib.sha256(staged.ckpt_path.read_bytes()).hexdigest() != staged.ckpt_sha256
            ):
                _cfg.abort(
                    _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"checkpoint verification failed after write: {staged.ckpt_path}",
                )
        except BaseException:
            with shield_sigterm(raise_on_exit=False):
                for path, prior in (
                    (staged.ckpt_path, prior_ckpt),
                    (staged.refs_path, prior_refs),
                ):
                    with contextlib.suppress(OSError):
                        if prior is None:
                            path.unlink(missing_ok=True)
                        else:
                            atomic_write_bytes(path, prior)
            raise
    return staged.ckpt_path


def _build_env_checkpoint(
    env: Any,
    stages: tuple[Stage0State, Stage1Result, Stage2Result],
    meta: EnvCheckpointMeta,
    *,
    require_git_trees: bool = False,
) -> PostMqcCheckpoint:
    c = env.cfg
    ct = (
        capture_live_tree(c.code_root)
        if require_git_trees or (c.code_root / ".git").exists()
        else "unreadable"
    )
    mt = meta.mem_tree or (
        capture_live_tree(c.memory_root)
        if require_git_trees or (c.memory_root / ".git").exists()
        else "unreadable"
    )
    req_id = meta.receipt_request_id or getattr(c, "receipt_request_id", "")
    agent_id = meta.receipt_agent_id or getattr(c, "receipt_agent_id", "")
    args = (meta.round_num, env.result.run_id, c.contract_path, c.code_root, c.memory_root, *stages)
    inp = CheckpointBuildInputs(
        *args,
        env.draft,
        env.provenance,
        meta.logged_ids,
        meta.summaries,
        ct,
        mt,
        meta.allocator_state,
        req_id,
        agent_id,
    )
    return build_post_mqc_checkpoint(inp)


def verify_stageable_env_checkpoint(
    env: Any,
    stages: tuple[Stage0State, Stage1Result, Stage2Result],
    meta: EnvCheckpointMeta,
    *,
    require_git_trees: bool = True,
) -> StagedCheckpointBytes:
    """Validate and pre-serialize checkpoint material before irreversible live promotion."""
    ckpt = _build_env_checkpoint(env, stages, meta, require_git_trees=require_git_trees)
    return stage_post_mqc_checkpoint(env.cfg.out_dir, ckpt)


def write_env_checkpoint(
    env: Any,
    stages: tuple[Stage0State, Stage1Result, Stage2Result],
    meta: EnvCheckpointMeta,
    *,
    require_git_trees: bool = False,
) -> str:
    ckpt = _build_env_checkpoint(env, stages, meta, require_git_trees=require_git_trees)
    return write_post_mqc_checkpoint(env.cfg.out_dir, ckpt).as_posix()


def _load_refs(ckpt_path: Path, raw_refs: Any) -> _d.Row:
    sr = _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT
    if not isinstance(raw_refs, Mapping):
        _cfg.abort(sr, f"{ckpt_path} lacks refs metadata")
    fn = _d.sval(raw_refs, "filename", CHECKPOINT_REFS_FILENAME)
    rp = (ckpt_path.parent / fn).resolve()
    if not rp.is_relative_to(ckpt_path.parent.resolve()) or not rp.is_file():
        _cfg.abort(sr, f"refs missing: {rp}")
    try:
        raw_b = rp.read_bytes()
    except OSError as err:
        _cfg.abort(sr, f"refs unreadable: {rp}: {err}")
    if not (exp := _d.sval(raw_refs, "sha256")) or hashlib.sha256(raw_b).hexdigest() != exp:
        _cfg.abort(_cfg.StopReason.CHECKPOINT_DRIFT, "refs SHA mismatch")
    try:
        loaded = json.loads(raw_b.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        _cfg.abort(sr, f"refs JSON invalid: {rp}: {err}")
    if not isinstance(loaded, dict):
        _cfg.abort(sr, f"refs not dict: {rp}")
    return loaded


def _norm_str_list_map(raw: Any) -> dict[str, list[str]]:
    return {str(a): [str(x) for x in b] for a, b in _d.as_map(raw).items() if isinstance(b, list)}


def load_post_mqc_checkpoint(path: Path) -> PostMqcCheckpoint:
    res = path.resolve()
    doc = _d.read_json_dict(res)
    if doc.get("schema") != CHECKPOINT_SCHEMA:
        _cfg.abort(_cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"bad checkpoint schema: {res}")
    refs, prov = _load_refs(res, doc.get("refs")), _d.as_map(doc.get("provenance"))
    raw: _d.Row = {**{a: doc.get(jk) for a, jk in _TOP}, **{a: refs.get(jk) for a, jk in _REFS}}
    raw.update({a: prov.get(jk) for a, jk in _PROVS})
    raw_round = raw["round_num"]
    if type(raw_round) is not int or raw_round < 1:
        _cfg.abort(
            _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"invalid checkpoint round {raw_round!r}: {res}",
        )
    raw["round_num"] = raw_round
    for k in (
        "run_id",
        "leaf_id",
        "task_doc_rel",
        "base_commit",
        "contract_path",
        "receipt_request_id",
        "receipt_agent_id",
    ):
        raw[k] = str(raw[k] or "").strip()
    for k in ("code_root", "memory_root", "code_tree_id", "memory_tree_id", "started_at"):
        raw[k] = str(raw[k] or "")
    for k in ("changed_files", "edited_cards", "same_file_entry_ids", "logged_call_ids"):
        raw[k] = [str(x) for x in (raw[k] or ())]
    for k in ("file_diffs", "baseline_dispositions"):
        raw[k] = {str(a): str(b) for a, b in _d.as_map(raw[k]).items()}
    for k in ("stored_base_by_id", "invariant_outcomes"):
        raw[k] = {str(a): dict(b) for a, b in _d.as_map(raw[k]).items() if isinstance(b, Mapping)}
    for k in ("provenance_items", "deterministic_alignments", "disposition_flips"):
        raw[k] = _d.as_maps(raw[k])
    raw["verified_test_nodeids"] = _norm_str_list_map(raw["verified_test_nodeids"])
    raw["linked_paths_by_inv"] = _norm_str_list_map(raw.get("linked_paths_by_inv"))
    raw["owned_entry_ids_by_inv"] = _norm_str_list_map(raw.get("owned_entry_ids_by_inv"))
    raw["required_cover_ids_by_inv"] = _norm_str_list_map(raw.get("required_cover_ids_by_inv"))
    raw["deleted_dependent_docs"] = {
        a: str(b) for a, b in _d.as_map(raw.get("deleted_dependent_docs")).items() if a and b
    }
    raw["allocator_state"] = dict(_d.as_map(raw.get("allocator_state")))
    raw["invariant_catalog"] = dict(_d.as_map(raw["invariant_catalog"]))
    raw["stage_summaries"] = dict(_d.as_map(raw["stage_summaries"]))
    raw["shared_prefix"] = str(raw.get("shared_prefix") or "")
    raw["shared_diff_files"] = [str(x) for x in (raw.get("shared_diff_files") or ())]
    raw["shared_has_verified_tests"] = bool(raw.get("shared_has_verified_tests"))
    raw["memory_base_commit"] = str(raw.get("memory_base_commit") or "")
    raw["handoff_draft"] = dict(
        _d.as_map(raw["handoff_draft"]) or {"entries": [], "records": [], "history": []}
    )
    return PostMqcCheckpoint(**raw)


def verify_checkpoint_identity(
    ckpt: PostMqcCheckpoint, expected: CheckpointIdentityExpectation
) -> None:
    """Verify stored checkpoint leaf, contract, task doc, receipt identity, and prior round."""
    sr = _cfg.StopReason.CHECKPOINT_DRIFT
    exp_leaf = expected.leaf_id.strip()
    if not exp_leaf or ckpt.leaf_id != exp_leaf:
        _cfg.abort(
            sr,
            f"checkpoint leaf_id mismatch (expected={exp_leaf!r}, observed={ckpt.leaf_id!r})",
        )
    exp_contract = expected.contract_path.resolve().as_posix()
    obs_contract = Path(ckpt.contract_path).resolve().as_posix() if ckpt.contract_path else ""
    if obs_contract != exp_contract:
        _cfg.abort(
            sr,
            f"checkpoint contract_path mismatch (expected={exp_contract!r}, observed={ckpt.contract_path!r})",
        )
    exp_task = expected.task_doc_rel.strip()
    if exp_task and ckpt.task_doc_rel != exp_task:
        _cfg.abort(
            sr,
            f"checkpoint task_doc_rel mismatch (expected={exp_task!r}, observed={ckpt.task_doc_rel!r})",
        )
    exp_round = expected.expected_prior_round
    if type(exp_round) is not int or exp_round < 1 or ckpt.round_num != exp_round:
        _cfg.abort(
            sr,
            f"checkpoint prior round mismatch (expected={exp_round!r}, observed={ckpt.round_num!r})",
        )
    exp_req, exp_ag = expected.receipt_request_id.strip(), expected.receipt_agent_id.strip()
    obs_req, obs_ag = ckpt.receipt_request_id.strip(), ckpt.receipt_agent_id.strip()
    if bool(exp_req) != bool(exp_ag):
        _cfg.abort(sr, "partial expected receipt identity for checkpoint verification")
    if bool(obs_req) != bool(obs_ag):
        _cfg.abort(sr, "partial stored receipt identity in checkpoint")
    if (exp_req or obs_req) and (obs_req != exp_req or obs_ag != exp_ag):
        _cfg.abort(
            sr,
            "checkpoint receipt identity mismatch "
            f"(expected=({exp_req!r}, {exp_ag!r}), observed=({obs_req!r}, {obs_ag!r}))",
        )


def verify_checkpoint_live_trees(
    ckpt: PostMqcCheckpoint,
    *,
    code_root: Path,
    memory_root: Path,
    expected_memory_tree: str,
    expected_code_tree: str = "",
) -> tuple[str, str]:
    sr = _cfg.StopReason.CHECKPOINT_DRIFT
    if (
        not expected_memory_tree
        or expected_memory_tree == "unreadable"
        or ckpt.memory_tree_id != expected_memory_tree
    ):
        _cfg.abort(sr, f"memoryTree mismatch ({ckpt.memory_tree_id!r})")
    if expected_code_tree and ckpt.code_tree_id != expected_code_tree:
        _cfg.abort(sr, f"codeTree mismatch ({ckpt.code_tree_id!r})")
    lc, lm = capture_live_tree(code_root), capture_live_tree(memory_root)
    if lc != ckpt.code_tree_id:
        _cfg.abort(sr, f"live code drifted ({lc!r})")
    if lm != ckpt.memory_tree_id:
        _cfg.abort(sr, f"live memory drifted ({lm!r})")
    return lc, lm


@dataclass(frozen=True, slots=True)
class CanonicalReviewBinding:
    """Parameters verifying detached repair authority against the live canonical task document."""

    task_doc_rel: str
    review_round: int
    expected_memory_tree: str
    remaining_finding_ids: tuple[str, ...]
    cached_directives: Mapping[str, tuple[RepairDirective, ...] | None]


def parse_repair_directives(raw: Any) -> tuple[RepairDirective, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        _cfg.abort(_cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT, "directives must be a list")
    return tuple(RepairDirective.model_validate(x) for x in raw)


def _collect_canonical_findings(
    mem: Mapping[str, Any],
) -> tuple[dict[str, tuple[RepairDirective, ...]], dict[str, str]]:
    canon: dict[str, tuple[RepairDirective, ...]] = {}
    descs: dict[str, str] = {}
    for f in _d.as_maps(mem.get("baselineFindings")):
        if k := _d.sval(f, "findingId"):
            canon[k] = parse_repair_directives(f.get("directives")) or ()
            descs[k] = _d.sval(f, "description")
    for f in _d.as_maps(mem.get("addedFindings")):
        if not (k := _d.sval(f, "findingId")):
            continue
        if "directives" in f:
            add_dirs = parse_repair_directives(f.get("directives")) or ()
            if k not in canon or not canon[k]:
                canon[k] = add_dirs
            elif add_dirs and add_dirs != canon[k]:
                _cfg.abort(
                    _cfg.StopReason.CHECKPOINT_DRIFT, f"conflicting added directives for {k!r}"
                )
        elif k not in canon:
            canon[k] = ()
        if (desc := _d.sval(f, "description")) and not descs.get(k):
            descs[k] = desc
    return canon, descs


def verify_canonical_review_directives(
    cfg: _cfg.PipelineConfig, binding: CanonicalReviewBinding
) -> tuple[dict[str, tuple[RepairDirective, ...]], dict[str, str]] | None:
    """Verify detached repair directives against current canonical baseline + added findings."""
    sr = _cfg.StopReason
    if cfg.ar.coordination_root is None:
        return None
    rel = binding.task_doc_rel
    tp = cfg.ar.coordination_root / "tasks" / cfg.ar.repo_id / rel if rel else None
    if tp is None or not tp.is_file():
        _cfg.abort(sr.CHECKPOINT_DRIFT, f"canonical task document missing: {tp}")
    if not (mem := _d.as_map(_d.read_json_dict(tp).get("memoryReviewState"))):
        _cfg.abort(sr.CHECKPOINT_DRIFT, "memoryReviewState missing on task doc")
    lat = _d.as_map((mem.get("recordedRounds") or [{}])[-1])
    rem_c = sorted(str(x) for x in (mem.get("remainingFindingIds") or ()))
    bad = lat.get("verdict") != "block" or int(lat.get("round") or 0) != binding.review_round
    bad = bad or _d.sval(lat, "memoryTree") != binding.expected_memory_tree
    if bad or rem_c != sorted(binding.remaining_finding_ids):
        _cfg.abort(sr.CHECKPOINT_DRIFT, "verdict drifted from canonical review state")
    canon, descs = _collect_canonical_findings(mem)
    verified: dict[str, tuple[RepairDirective, ...]] = {}
    for fid in binding.remaining_finding_ids:
        if fid not in canon:
            _cfg.abort(sr.CHECKPOINT_DRIFT, f"finding {fid!r} missing from canonical review state")
        if not (c_dirs := canon[fid]):
            _cfg.abort(sr.UNSTRUCTURED_REVIEW_DIRECTIVES, f"canonical {fid!r} lacks directives")
        cached = binding.cached_directives.get(fid)
        if cached is not None:
            sig_c = tuple((d.action, d.target, d.refNumbers) for d in cached)
            sig_k = tuple((d.action, d.target, d.refNumbers) for d in c_dirs)
            if sig_c != sig_k:
                _cfg.abort(sr.CHECKPOINT_DRIFT, f"cached directives for {fid!r} drifted")
        verified[fid] = c_dirs
    return verified, descs


def restore_stage_objects(
    ckpt: PostMqcCheckpoint,
) -> tuple[Stage0State, Stage1Result, Stage2Result, _d.HandoffDraft, _d.ProvenanceLedger, set[str]]:
    cat: _d.Row = {"invariantCatalog": copy.deepcopy(ckpt.invariant_catalog)}
    if ckpt.memory_base_commit:
        cat["gitMeta"] = {"memoryBaseCommit": ckpt.memory_base_commit}
    nodes = {k: list(v) for k, v in ckpt.verified_test_nodeids.items()}
    diffs, chg = dict(ckpt.file_diffs), list(ckpt.changed_files)
    s0 = Stage0State(
        ckpt.leaf_id,
        ckpt.task_doc_rel,
        ckpt.base_commit,
        copy.deepcopy(cat),
        {},
        diffs,
        chg,
        nodes,
        shared_prefix=ckpt.shared_prefix,
        shared_diff_files=frozenset(ckpt.shared_diff_files),
        shared_has_verified_tests=ckpt.shared_has_verified_tests,
    )
    s1 = Stage1Result(edited_cards=list(ckpt.edited_cards), post_stage1_bundle=cat)
    inv_o, sbase = copy.deepcopy(ckpt.invariant_outcomes), copy.deepcopy(ckpt.stored_base_by_id)
    s2 = Stage2Result(
        inv_o,
        sbase,
        set(ckpt.same_file_entry_ids),
        linked_paths_by_inv=copy.deepcopy(ckpt.linked_paths_by_inv),
        owned_entry_ids_by_inv=copy.deepcopy(ckpt.owned_entry_ids_by_inv),
        required_cover_ids_by_inv=copy.deepcopy(ckpt.required_cover_ids_by_inv),
        deleted_dependent_docs_by_id=dict(ckpt.deleted_dependent_docs),
    )
    rd = ckpt.handoff_draft
    es, rs, hs = (copy.deepcopy(list(rd.get(k) or ())) for k in ("entries", "records", "history"))
    draft, items, s = _d.HandoffDraft(es, rs, hs), [], _d.sval
    for i in ckpt.provenance_items:
        p = tuple(str(x) for x in (i.get("parentCallIds") or ()))
        a = (
            s(i, "itemKind"),
            s(i, "itemKey"),
            s(i, "sourceCallId"),
            s(i, "phase"),
            s(i, "promptSha256"),
        )
        det = _d.DeterministicOrigin.from_document(i.get("deterministicOrigin"))
        items.append(_d.ProvenanceItem(*a, str(i.get("modelReasoning") or ""), p, det))
    da, df = copy.deepcopy(ckpt.deterministic_alignments), copy.deepcopy(ckpt.disposition_flips)
    prov = _d.ProvenanceLedger(items, da, df, dict(ckpt.baseline_dispositions), ckpt.started_at)
    prov.snapshot_baseline_dispositions(draft.to_strict_dict())
    return s0, s1, s2, draft, prov, {c for c in ckpt.logged_call_ids if c}
