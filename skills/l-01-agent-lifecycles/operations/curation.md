<!-- ar:roles all -->
# Operation — Curation

Reject invalid packets; atomic leaves review at master integration.

<!-- ar:roles manager -->
Before first/resumed knowledge foundation, read [foundation](../reference/curator/repository-foundation.md#enter-through-the-real-foundation-task).

<!-- ar:roles curator -->
## Workflow

Verify writer outputs resolve in `workspace.memoryRoot`. Read `worktree_status`; knowledge_write resolves the worklist; repair a refused worklist before ingest; read scoped `knowledge_read` + full `knowledge_diff` before semantic changes. Use `knowledge_read` curation_bundle/search/records (skip intake check unless bundle fails). Call `knowledge_write` `commit: true` directly when ready.

Record staleness known at task intake as the task’s curation work.

1. Reconcile intent/code; verify card sentences vs code.
2. Ingest invariants in scope; update families only with justification + re-examined guarantee.
3. Route notes to file/route/entity or Operational-Notes (edit entities for real changes only).
4. Update cards/sidecars/prose; run leaf-scoped `route_index_refresh`.

<!-- ar:roles all -->
### Checks and gates

Report sidecars, overviews/indexes/entities, `git diff --check`, full `memory_quality_check` (scoped checks never substitute; rerun until `curatorActionableCount=0` + `qualityChecklistStatus=ready-for-closeout`). It covers integrity (`knowledge_integrity_check` for routes only). Closeout runs stale `dependent` check (see exceptions). Non-authoring seat runs [OM-2](../criteria/onboarding-memory.md#om-2--independent-fact-check-of-curated-knowledge).

<!-- ar:roles manager -->
Curator runs no Git writes, edits no code/gate/lifecycle/contract/closeout state, invents no hash, advances no uncommitted fingerprint, adds no silencing attestation.

<!-- ar:roles all -->
Curation is evidence, not a gate. On `checklistStatus=coherence-required`, run `curator_coherence` `prepare`->`publish` (1/candidate or empty)->`validate` before closeout; never re-validate post-closeout trees.

<!-- ar:roles curator -->
Keep partial/refused handovers partial. Send memory candidate to Reviewer via `role_message` (sibling role, leaf refs, whole IDs); write -> `memory_quality_check` -> coherence; stop at `validate` `closeoutReady: true` unless changed. Guided-pipeline Curator seats open from checked Reviewer code-PASS intake (or explicit standalone Dashboard launch), deliver candidates directly to Reviewer, repair canonical sealed blocking findings within the review-round budget, and leave closeout-ready reporting to Reviewer. Send evidenced code concerns to Worker+Reviewer; repair no code, author no false knowledge.

<!-- ar:roles all -->
Manager notices: delivery/seat, authority, beyond-limit passes, disputed findings, reserved sync steps; sync memory conflicts -> Curator; cross-leaf needs named dependency.
