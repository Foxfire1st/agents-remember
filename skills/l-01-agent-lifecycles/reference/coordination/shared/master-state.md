# Maintain master state

This file gives Managers, Architects and Orchestrators acting within their assigned scope the rules for updating master state through completion. It grants no additional authority.

## Update the master after starts, handovers and landings

In the same turn as each start, role handover and landing, update the master document's parts changed by that act: its status note, counts, order state and **In work now** section. Include the task, stage, agents and time since that state began. Leave product-mirrored stage fields with their existing owner; do not write a contradictory second status.

At each status read, compare the master page with the Manager's last handover, renew lagging parts and tell the Manager. Identify stalls from task progress: fifteen minutes without an active turn, or a ready task left unstarted.

## Finish documentation before master completion

Before completing a master, check that its documentation task has changed or confirmed every document made stale by the master's tasks. Do not report the master complete while that documentation remains stale.

## Verify a standalone master before push and pull request

Before pushing a standalone `pull-request` series master (either a `final` release when every non-abandoned leaf is integrated, or a `checkpoint` release while leaves remain planned/in-progress), run the pre-PR gate in order:

1. Produce the attestation outside the worktree by running `python -m agents_remember.cli.master_full_check --contract <series-contract.md> [--intent final|checkpoint]`. This runs the knowledge gate (`MIK-R09`) and, when user-layer `orchestration.qualityGate.masterFullCheck` is `true`, executes Dagger `full` mode inside an isolated clone, retaining the certifying manifest under the series's outside scratch (`master-full-check/`). A `checkpoint` attestation never satisfies a `final` release.
2. Confirm readiness read-only with `worktree_integrate` (`dry_run=true`) on `agents-remember-task`. This validates the paired master commits, trees, bases, `releaseIntent`, `MIK-R09`, and matching attestation without writing to the worktree, contract, or scratch.
3. Push the paired code and memory master branches. Both the code repository's `.githooks/pre-push` and the memory repository's provisioned pre-push hook verify their pushed `refs/heads/ar/*` series master commit against the paired local branch tip and matching attestation (leaf branches are untouched); missing or older verifiers fail closed and direct you to run `runtime_install` first.
4. Right before merging the pull requests, revalidate both remote PR head/base pairs together so neither the code nor the memory target drifted after push.

## End a standalone master

A standalone master (a series that no sprint commands) whose pull request has merged onto the target branch ends in three steps, run in order by the Manager:

1. Call `worktree_record_landing` on `agents-remember-task` with the merged code commit (and the merged memory commit where external memory is configured). This verifies reachability on both the code target and external-memory target, records the pull-request landing, and refuses an abandoned contract or task document. While a completed master's merged landing remains unrecorded, subsequent `worktree_sync`, `worktree_start`, and `worktree_integrate` calls refuse with `landing-unrecorded` and point to `worktree_record_landing`.
2. Call `lifecycle_finalize_task` on `agents-remember-task` on the series contract. This cleans up the series branch and worktree folder, releases the series activation, and marks the master document `Completed`. Do not call `task_doc set_status` before finalization.
3. Call `task_doc` with `operation="retire_master"` on `agents-remember-task` (dry run first) to archive the completed master folder into `0_archive/`. Finalization never archives a series master.

## Standing masters and partial releases

An ongoing standing master that still has non-abandoned planned or in-progress leaves never uses terminal `worktree_record_landing` (`checkpoint=false`), because marking the master `completed` locks out later leaves. After a partial pull-request release merges onto the target branch, either run `worktree_sync` on the standing master to advance its base or call `worktree_record_landing` with `checkpoint=true` to record a durable nonterminal partial-landing acknowledgement while leaving the master open. Starting or integrating a subsequent leaf refuses with `landing-unrecorded` until the merged partial increment is synced or acknowledged.

## Abandon a master and settle a landing's debt

Set an atomic master's document to `abandoned` or `Completed` before `worktree_abandon`: the call refuses `abandon-master-not-terminal` while the document reads anything else, and it writes `abandoned` there, whatever it read. A master whose work already stands on its source line may still be abandoned; the answer measures that by ancestry, not by the recorded landing cells, and carries `landedWork` as `{state, branch, line}` with a sentence in its `summary` that nothing of the work is lost.

Pre-merge `worktree_integrate` and leaf `worktree_record_landing` hard-refuse all knowledge-gate findings. On a final master's `worktree_record_landing` where the validator, landing-chain proof, and both target reachabilities pass and every remaining finding is post-landing knowledge debt (stale entries and/or stale dependent documents), the tool stages `.ar-sidecars/post-landing-debt.json` beside `series-contract.md` (recording `prePrGate` and the repair route) before recording the landing, and returns both `staleEntries` and `staleDocuments` across preview, apply, and `already-recorded` retries. `task_doc` `retire_master` carries `postLandingDebt` unchanged into the retirement proof and answer; retirement never clears or forgives debt. Untouched open history files already byte-identical in the target base appear in non-refusing `inheritedOpenHistory`. Refusals group findings by rule code (structural and rare blockers before bulk stale entries, with per-code totals and a pointer to the complete findings in `log`). A cleanup that refuses because the integration is incomplete names `worktree_record_landing` as its next step, and a leaf closeout still refuses stale entries.
