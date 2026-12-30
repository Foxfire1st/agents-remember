# Worktrees And Closeout

The worktree tools create a task's worktrees, find the task's [enclosure](../concepts.md#enclosure)
again from its exact address (see [Stable Address And Enclosure](#stable-address-and-enclosure)),
land the task, archive the enclosure's records at the end, and clean up. The
[authorized closeout operation](https://github.com/Foxfire1st/agents-remember/blob/main/skills/l-01-agent-lifecycles/operations/closeout.md)
of the skill keeps three rules: a closeout commits exactly the code and memory input that was
validated and accepted, unchanged; it commits only after approval; and it commits the code before
the memory. What a closeout or a landing may commit is decided by the
accepted pair of a code commit and a memory commit, their ancestry and the Git refs that the tools
recorded. The file `memory.md`, the [memory attribution cache](../concepts.md#memory-attribution-cache),
is ignored by Git and computed from the trailers of memory commits; nothing in it allows or blocks a
closeout or a landing.

## When To Use It

Use the worktree tools under their [lifecycle authority](https://github.com/Foxfire1st/agents-remember/blob/main/skills/l-01-agent-lifecycles/operations/closeout.md) when:

- a task needs isolated code and memory worktrees;
- a closeout needs code and memory commits mapped in `memory.md`;
- a task's lifecycle state must be read by its address, or an interrupted direct landing recovered;
- you want explicit preview, approval, landing, and cleanup boundaries.

## One Owner Per Plane

```mermaid
flowchart TD
    T[JSON task document<br/>planning, progress, order of the tasks]
    D[Closeout door of the task<br/>no tool of the tool server creates one]
    Q[Closeout queue of the sprint<br/>valid-built or invalid-empty]
    C[Worktree contract<br/>state of the closeout and of the landing]
    L[Enclosure locator<br/>the address of the enclosure only]
    M[Enclosure manifest]
    J[Operation journal<br/>direct landings]
    A[Archive outside the enclosure + archive record]
    R[Landing on the protected branch]
    T --> Q
    D -.-> Q
    C --> L --> M --> J
    J --> A
    C --> R
    J --> R
```

Each box has one owner. The [closeout door](../concepts.md#closeout-door) of a task is the record
by which the task waits for closeout, in the file `<enclosure>/reports/closeout-door.json`.
The file holds the current closeout-door generation. A generation is one version of the record: it
carries a `generationId`, and a change of its disposition rewrites the same generation; a new generation names the one before it in
`predecessorGenerationId`. A generation has one of the dispositions `waiting`,
`deferred`, `withdrawn` or `claimed`. No tool of the tool server creates a closeout door, and
`worktree_closeout_apply` reads none; the dashed arrow shows that the closeout queue reads the
waiting doors. The
[closeout queue](../concepts.md#closeout-queue) of a sprint lists the tasks whose door waits and is
rebuilt from the task documents and the waiting doors; without a door it lists no task. The worktree
contract records the state of the task's closeout and of its landing, and `worktree_integrate` lands
the closeout that the contract records. The enclosure locator, the enclosure manifest and the
[operation journal](../concepts.md#operation-journal) find a task's enclosure, and the journal
records each direct landing (see
[Stable Address And Enclosure](#stable-address-and-enclosure)); the archive and its
[archive record](../concepts.md#archive-record) keep them after cleanup (see
[Terminal Cleanup](#terminal-cleanup)). A landing moves the protected branch it lands on one task
at a time (see [Landing Serialization](#landing-serialization)).

Task documents remain writable during every closeout phase. `worktree_closeout_apply` runs the
whole closeout inside the call: it spends the approval of the closeout, commits the code, commits
the memory and records the closeout in the worktree contract. Nothing runs after the call returns.

The closeout queue contains only the current `waiting` closeout-door generations. It never owns
selection history, attempts, commits, recovery, landing, or audit: the worktree contract holds the
state of a closeout, and the operation journal holds a direct landing, whether the closeout queue
is `valid-built`, `invalid-empty` or absent.

## Stable Address And Enclosure

The worktree contract of a task, its file `series-contract.md`, is the stable public address: the
worktree tools take its path in `contract_path`, and the path stays the same for the whole life of
the task, also after cleanup and for a successor that reopens it (see the
[worktree contract](../concepts.md#worktree-contract)). `worktree_start` publishes:

1. one enclosure locator for that contract, which holds only the address of the enclosure;
2. one immutable `.lifecycle/enclosure-manifest.json` in the enclosure;
3. the exact initial contract generation;
4. the operation journals of the enclosure as direct landings are accepted.

Lifecycle reads use exactly two strict routes:

```text
live:     contract address -> enclosure locator -> enclosure manifest -> operation journal
terminal: contract address -> enclosure locator (terminal-archived) -> exact external archive
                                            + archive record + surviving contract truth
```

A live read follows the contract's address to the enclosure locator, from there to the enclosure
manifest, and from the manifest to the operation journal. A terminal read, after cleanup, follows the
address to the enclosure locator in the state `terminal-archived`, and from there to the archive
outside the enclosure, its archive record and the state that the worktree contract keeps.

Attach, operation control, and live recovery use only the live route. A terminal enclosure locator
is never reinterpreted as permission to follow the old path of the enclosure: the archive
preserves the collected manifest and journal, and the configured contract supplies current cleanup
truth. Neither route scans task documents or worktree folders, infers a name, trusts an enclosure
path that the caller supplies, or uses `reports/` as lifecycle authority.

`worktree_status` is the public status action for either route. In the live state it reports, for
a direct landing, the current journal generation and the executable controls. In the terminal state it distinguishes
archive-ready from cleanup-completed and reports the surviving contract state; it does not claim
that the old enclosure remains addressable. If the enclosure locator is archive-ready but contract cleanup is
not yet `completed` or `abandoned`, retry the archive's exact accepted public disposition with its
archived arguments: `worktree_cleanup` or `worktree_abandon` with the accepted `force` value. The
archive request identity durably binds this typed `cleanupArguments` object. Status and
terminal-request conflicts return it with the exact
public `nextArgs`; a retry with different arguments refuses rather than revising, defaulting, or
falling back. Do not route that terminal retry through `worktree_operation_control`.

## Task Mutation And Closeout Queue Rebuild

A `task_doc` write that is valid in itself is written first. In the same step the tool takes every
sprint that governed the task before or after the write, marks the closeout queue of each as
`invalid-empty`, a state in which the queue lists no task, and rebuilds each queue on its own
from the current task documents and the current waiting closeout doors. The answer's
`projectionEffects` names each sprint and carries an exact `nextAction` when a rebuild did not
finish.

Run the call that `nextAction` names: `closeout_queue` with `action: "rebuild"` and the sprint's
`sprint_task_document_ref`. Do not reject or roll back the task write, and do not keep a closeout
queue that is out of date. The closeout queues of unrelated sprints and repositories keep their
revisions.

## Closeout And Recovery

Requested certification runs through Dagger and commits nothing. A
[certification](../concepts.md#certification) is a full run of a code repository's checks and
tests that a person asks for. The
[repository certification profile](repository-certification-profile.md) and its loader govern that
explicitly requested work, not ordinary closeout.
Ordinary closeout runs no gate but the invariant gate: it judges the exact code/memory pair
and publishes the authorized Git transaction without running the
[certification gates](../concepts.md#certification-gate),
code-quality checks, test suites, or independent review. Missing certification profiles or
results do not block this transaction. A closeout also runs the pre-commit hook of the repository
on each tree that it commits; see below.

That gate is the [knowledge gate](../concepts.md#knowledge-gate) of the
[knowledge system](knowledge-system.md#worklist-validator-and-gate); "invariant gate" is the word
of the product's refusal text. `worktree_closeout_preview`
and `worktree_closeout_apply` read one verdict on the task's code candidate tree and memory tree,
so a preview does not promise a closeout that the apply refuses. A refusal is
`knowledge-gate-refused` and carries its findings.

The same verdict checks the catalogue `entities.md` of the memory against the code candidate. A
row that cites a file the code candidate does not hold refuses the closeout at the preview,
before the code commit, and nothing is committed on either side. The refusal names the catalogue
file, the row and the missing paths. It says to re-point the row's evidence list to files the
candidate holds.

A [route review](../concepts.md#route-review) is the verdict of the
code review of the task, which the Reviewer records after that review with the `task_doc` operation
`record_route_review`. `worktree_closeout_preview` and `worktree_closeout_apply` do not read it:
they refuse no candidate for a missing, blocking or stale route review. After a `worktree_sync` in
which the incoming line changed no path that the reviewed change touched, the Worker runs its
focused tests once more, and no new review round opens. Its focused tests are the tests that its
instructions choose by searching the repository's test files for each path and name the change
touches.

One part of Agents Remember, the publication owner, writes the commits of a closeout and of a
direct landing. It writes the judged tree as a commit object with `git commit-tree`, with the branch head
that the tools admitted as its parent, and then moves the branch only if the branch still points
to that head (an expected-old ref transaction). It holds a per-worktree lock,
refuses a conflict or a moved ref, gives the index back as it found it, and keeps recoverable
evidence for each leg, the code commit and the memory commit. Git runs no commit hook for
`commit-tree`. A `reference-transaction` hook of the repository, which Git runs whenever a ref
moves, still runs when the branch moves and may refuse the move.

Because Git runs no commit hook for `commit-tree`, the publication owner runs the pre-commit hook
of the repository itself, before it writes a commit. It resolves the hook as Git does
(`core.hooksPath`, else the hooks folder of the repository) and starts it with the index holding
exactly the tree to be published. The landing is refused and no ref moves when the hook fails,
when its run changes the index or a tracked file, when it cannot run, or when it does not end
within `orchestration.landing.commitCheckTimeoutSeconds` of the
[settings reference](settings-json.md). A commit that the closeout or `direct_landing` writes
after a passed check carries the trailer `Commit-Check-Pass: tree=<tree> hook=<hook>`; `hook` is
`none` for a repository without a pre-commit hook. `worktree_integrate` accepts a commit whose
trailer names the tree of that commit, and it runs the hook itself on a candidate without such a
trailer. A landing checks every side whose commit it publishes: a side whose commit the landing
line already stands on adds no commit, so the hook is not run for it. The commit of
`memory_baseline_adopt` passes the same check and carries the trailer
`Code-Commit:` only. No argument of these tools skips the check.

`worktree_closeout_apply` first validates every enabled explicit nonblank commit message. Then it
runs the whole closeout inside the call: the approval of the closeout, the code commit, the memory
commit and the record in the worktree contract. It answers the state reached, `closed` or a
refusal such as `blocked` or `closeout-gate-blocked`. Nothing runs after the call returns, and
there is nothing to poll. The closeout reads no [closeout door](../concepts.md#closeout-door), and
no tool of the tool server creates one.

`worktree_status` reports the state of the task and, for a direct landing, its current generation
in the operation journal with the `worktree_operation_control` action that it names. Its landing
facts name the line the task lands on, which is its master's line whenever the task belongs to one,
and they list every participant of that landing as a row with its `state` and the `factState` of
that state. A pull-request row's state is `absent`, with the detail that no pull request is part of
this route, where the contract's integration strategy is set and is not the pull-request one; a
route without a strategy, and a pull-request route whose pull request is not opened yet, reads
`planned`, and a route whose observation needs `gh` reads `unknown` with `factState` `missing` while
`gh` is unavailable. That tool
takes an `operation_kind` of `closeout`, `integrate` or `direct-landing`, its `action` is `retry`,
`recover`, `resume`, `cancel`, `retire` or `supersede`, and it also takes `contract_path`,
`expected_generation` and `intent_note` (see
[Closeout and landing](mcp-tools.md#closeout-and-landing)). Only a direct landing leaves a run in
the journal and can be controlled. For `operation_kind` `closeout` or `integrate` the call is
refused with `lifecycle-operation-retired`, which names `worktree_closeout_apply` or
`worktree_integrate` as the way on: a closeout and an integration run inside their own call and
record nothing. The replacement is returned when the journal has no record of that kind or the
requested generation matches an older record. A mismatch returns `lifecycle-generation-changed`
with the requested and observed generation. Older records remain visible for audit. For a direct
landing, a failure before any output may retry the same input or cancel; a changed input needs a
new `direct_landing` call, because `supersede` is refused for a direct landing with
`lifecycle-direct-supersede-unavailable`. Ambiguous or proven output must recover the same
generation. Rows of the closeout queue, raw Git,
repeat-from-scratch, reports, and journal edits are not recovery paths.

## Raw Git Identity Boundary

A task's declared identities are the three commits that a review of the task was recorded
against: the head of the work branch, the code-base commit that the capture was taken from, and the
recorded base of the memory work branch. `worktree_sync` is the only route that moves them *under
measurement*: it merges the [official line](../concepts.md#official-line) into the work branch,
re-captures the candidate, and records a rebinding that names what moved. Everything else that can
move them is ordinary Git, and ordinary Git leaves no record behind.

The review surface therefore measures the boundary itself. It asks each declared identity of the
repository that it names, and it states which of them the repository no longer shows. A retained
uncommitted candidate supplies a tree pin without an observed work-branch head; that ancestry
channel reports `not-measured` rather than filling the missing head from today's checkout.

The boundary performs no reconciliation. A replaced identity marks the review stale, disables
submission against it and names the identity that was replaced. The reviewed comparison generation
stays exactly where it is, so it stays inspectable. A boundary that could not take its comparison
at all renders `not-measured` with the reason rather than a current review: a checkout that left
its declared branch, a recorded object that is gone, or a generation that could not be read. It
does not disable submission, because no movement was observed.

The same statement is attached to the closeout and landing results. There it is a statement and
never a gate: it refuses nothing, and the closeout's and the landing's own source-lineage checks
remain the only checks on that transaction.

The table below is the support matrix of the product: the code holds the same table, and the
review states each boundary by one of its rows. The shapes are the ones a repository's own history
can show, `unchanged` is the measured absence of any of them, and the four this system does not
reconcile say so rather than being implied by omission. In the column "Boundary state", `current`
means that no declared identity was replaced, `stale` means that one was replaced and the review
can no longer be submitted against, and `not-measured` means that the comparison could not be
taken.

| Transition | Measured signature | Boundary state | Reconciliation | Recovery |
| --- | --- | --- | --- | --- |
| `unchanged` | every declared identity is still exactly the identity the comparison recorded: the candidate commit, the code-base commit and the memory work branch's base are all at their recorded values, so nothing was observed to move | `current` | **supported** | none required for the declared identities; this boundary compared all of them and found each still exactly where the reviewed tree comparison recorded it, so no shape was observed to reconcile |
| `ordinary-append` | the recorded candidate commit is still an ancestor of the branch tip and the tip has moved past it: the branch advanced without replacing anything the comparison recorded | `current` | **supported** | none required for the recorded identities; the branch moved forward from the recorded candidate commit without replacing it, which is the ordinary shape of work continuing under an already-recorded tree comparison |
| `rebase` | the recorded candidate commit is a readable commit object that is not an ancestor of the branch tip, so the branch was rewritten | `stale` | **unsupported** | open a new live review from the rebased tip to record the exact successor tree comparison; the previous comparison remains inspectable, and this system does not replay or reverse a rebase |
| `cherry-pick` | the branch tip differs from the recorded candidate commit while the recorded candidate commit is still an ancestor, or the code and memory trees differ while both commits still resolve | `current` | **unsupported** | record a successor tree comparison from the advanced tip -- the pick is never identified from an ancestry check alone, and no record that already exists measures it: the managed-sync rebinding exists only once a sync has carried the official line and resolved a pair, the reopen channel reports the recorded comparison's availability rather than the pick, and this boundary's own state stays 'current'. A sync that carries nothing resolves no pair and records no rebinding, so it is not a measurement of the pick either |
| `revert` | the branch advances by exactly the commits that undo earlier ones: the recorded candidate commit stays an ancestor and no ancestry check can tell the undo from any other new commit | `current` | **unsupported** | record a successor tree comparison from the branch as it now stands; a revert is never inferred from an ancestry check, and the code tree and memory candidate tree this boundary does not compare are the existing owners' measurements to take |
| `branch-switch` | the code worktree is not on the branch the contract declared -- a detached HEAD or another branch -- so the work-branch comparison cannot be taken at all | `not-measured` | **unsupported** | return the worktree to its declared work branch, then read the boundary again; this system never checks a branch out on a reader's behalf and never mutates a checkout |

The recovery is a new live review that records the exact successor code and memory tree comparison.
The previous tree comparison remains retained evidence. A boundary that could not compare a channel reports
that absence with its reason instead of a verdict, and no state that was not measured is rendered as
one that was.

## Landing Serialization

`worktree_integrate` lands the closed task into its configured source branch. It preserves
same-target protected-ref serialization, current code+memory base-pair admission,
`worktree_sync`, irreversible-edge revalidation, and atomic-blocker exclusion. Those rules may
refuse only the conflicting landing edge; they never veto task authoring.

`worktree_integrate` runs the landing inside the call and leaves no record in the operation
journal. The closeout queue is not involved. Clean final local `worktree_integrate` clears any
staged `.ar-sidecars/post-landing-debt.json` (and legacy copies) legacy-first and clears
`contract.stale_entries` before publishing `completed`. Both `worktree_integrate` and
`worktree_checkpoint_landing` advance protected branches via `refs/heads/`-qualified expected-old
compare-and-swap, refreshing any owned code checkout immediately after the code ref moves and
before the memory compare-and-swap runs (preserving unrelated edits or untracked files, failing
closed on Git diff/status errors, and never reverse-CASing a landed code ref if memory CAS fails).
On a failed ref move, live protected refs are re-read (failing closed on unreadable refs) to
classify `integration-ref-race` (`failureKind: "ref-moved"`, only when the failed ref actually
moved) separately from `integration-ref-update-refused` (`failureKind: "git-refusal"`, carrying
verbatim `gitError` without claiming movement); both answers keep `failureKind`, `codeRefLanded`,
`codeCheckoutRefreshed`, and `gitError` inline while placing `expected`, `observed`, `recovery`,
and optional `codeCheckoutRefreshError` in the detail log. After a leaf landing it also asks, out
of band, for the master's new memory tip -- the next leaf's base -- to be built as a knowledge
index; the request runs in a bounded child, writes no operation-journal record, and never delays
the landing or changes its answer (see [the knowledge index](../concepts.md#knowledge-index)).

A task can land no commit: its landing equals the code and memory pair it started from or was
last synced to. Such a task keeps its place on the master's line. The answer of
`worktree_integrate` or `worktree_record_landing` then carries `emptyLanding: true`: the landing
added no commit. The closeout preview of the master lists the ids of these tasks in
`emptyLandings`, because they stand on the master's line without a commit of their own and so
without a place in the order of its commits.

A master whose tasks were published through pull-request merges can close out. The closeout
checks the master's line step by step and admits a merge commit of exactly this shape: it has two
parents, the second parent is the landed commit of one task, that commit descends from the first
parent, and the tree of the merge equals the tree of that commit. A merge of any other shape is
not admitted as a publication. [The landing workflow of a repository](../workflows.md#the-landing-workflow-of-a-repository)
describes how a repository lands by pull request.

When a landing makes documents stale, the answer of `worktree_integrate`,
`worktree_checkpoint_landing`, `worktree_record_landing` or `direct_landing` carries
`staleDocuments`: the `count`, the `documents` and the `knowledge_read` call that lists them
(`view: "dependent"` with `staleOnly: true`). Resolving the standing base from `contract.sync_log`
verifies synced base commits with strict ancestry probes, so an unreadable synced base commit
yields `state: "uncomputable"` (and refuses master-ending and recorded landings) instead of falling
back silently to the original base pair. When the staleness cannot be computed at all, the
field holds `state` (`uncomputable`) and `detail` instead. When the state of some documents cannot
be established, it holds `state` (`unverifiable`) and `detail` beside `count` and `documents`. An
ordinary landing is not refused for stale documents or for a state it could not read. Only the
pre-merge landing (`worktree_integrate`) that finishes a master is refused with
`knowledge-dependents-stale-at-master-end` while a document that this master made stale is still
stale, and every master-ending landing is refused with `knowledge-worklist-incomplete` or
`knowledge-unverifiable-at-landing` when that state could not be computed or established.

A master's recorded landing (`worktree_record_landing`) evaluates disabled-mode and
`contract-abandoned` checks first, then requires both non-empty commit arguments to be strict
7–64 hex commit OIDs (rejecting refs, revision syntax, hex-named ref collisions, ambiguous
prefixes, and non-commit objects with `invalid-commit-oid`) and canonicalizes them to full
lowercase hex. It verifies reachability on `refs/heads/`-qualified local target branches for both
the code landing target and, when external memory is configured, the external-memory landing
target (failing closed on Git ancestry errors). Recorded pull-request landings
(`integration_strategy: "pr"`) share default-branch target fallback across `carryover_done` and
`lifecycle_finalize_task`, admitting closed sprint-commanded masters whose PR bypassed the sprint
branch directly onto the repository default branch and reporting the matched `targetBranch` on
finalize (while non-PR local merges remain strictly bound to `source_branch`). Judged code never
regresses to a prior checkpoint: `checkpoint: true` always judges the canonical incoming landed
code directly, and final `checkpoint: false` never substitutes a prior checkpoint's
`integrated_code_commit` (using `contract.code_commit` only for a completed, pair-matched closeout
strictly past any prior checkpoint across all integration states). Pre-merge `worktree_integrate`
and leaf `worktree_record_landing` hard-refuse every knowledge-gate finding. On a final master's
recorded landing, when the knowledge validator, the landing chain's own proof, and both target
reachabilities pass and every remaining finding is post-landing debt (stale knowledge entries
and/or stale dependent documents), `worktree_record_landing` stages a durable debt file
(`.ar-sidecars/post-landing-debt.json`, recording whether a pre-PR attestation matched and naming
the repair route) beside the contract before publishing `completed` status; clean final recordings
clear staged `post-landing-debt.json` legacy-first and clear `contract.stale_entries`. The whole
answer carries both `staleEntries` and `staleDocuments` consistently across preview, apply, and
`already-recorded` retries. A cut answer considers the landing state, the next step's sentence and
tool, `staleEntries.count`, `staleDocuments.count` and up to 20 IDs in `staleEntries.record` in
that order, keeping each as it fits. If the IDs do not fit, the answer names `staleEntries.record`
in `cut.omittedFields` when the omission fits. Otherwise, the omitted field contributes only to
`droppedFields`. The named detail file keeps the complete debt record and findings. The worktree
contract keeps the stale entry keys, and `task_doc` `retire_master` matches `post-landing-debt.json`
(or falls back to `contract.stale_entries`) only when `integration_status` is `completed` and
`integrated_code_commit` is non-empty, carrying structured `postLandingDebt` unchanged into the
retirement proof and answer; retirement never clears or forgives debt. A cleanup that refuses
because the integration is incomplete names `worktree_record_landing` as its next step.

Knowledge-gate refusals group findings by rule code instead of silently truncating the tail: the
header states the total count and each rule code's count (including stale document counts),
structural and rare blockers appear before bulk stale-entry findings, at least the first finding of
each distinct rule code is shown, and omitted entries emit an explicit pointer to the complete
findings in the log file. Untouched open history files already byte-identical in the target base
are surfaced in non-refusing `inheritedOpenHistory` rather than causing a refusal.

When a completed master's paired code and memory branches are strictly ahead of their recorded base
and already reachable from either `refs/remotes/origin/<source_branch>` or the remote default
branch (`refs/remotes/origin/<default>` via `refs/remotes/origin/HEAD`, checked in that order per
leg and failing closed on unreadable refs or Git ancestry errors) while the contract is not yet
recorded as `completed`, subsequent `worktree_sync`, `worktree_start`, and `worktree_integrate`
calls refuse with `landing-unrecorded` and point to `worktree_record_landing`. A master counts as
final-completed only when its `task.json` is readable and zero open (`planning` or `inProgress`)
non-abandoned leaves remain (a contradictory `Completed` master that still lists open leaves is
not final-completed). Non-empty `worktree_record_landing` with `checkpoint: false` on an open
series master refuses with `master-not-completed` from `not-started`, `blocked`, or `checkpointed`
states (pointing to `checkpoint: true`), while valid empty, all-abandoned, and fully completed
standalone PR masters pass and empty-commit queries on `checkpointed` contracts remain idempotent
`already-recorded`. An ongoing standing master that still has non-abandoned planned or in-progress
leaves never requires a terminal `completed` record: `worktree_sync` remains allowed to advance its
base, and `worktree_record_landing` with `checkpoint: true` (series contracts only; leaves refuse
`contract-not-a-series`) stages a durable nonterminal partial-landing acknowledgement in
`<contract_dir>/.ar-sidecars/partial-landings.json` (bounded to 32 ancestor-pruned entries,
stamping live work-branch tips as `codeTip`/`memoryTip` only when contained in the landed commit
and rejecting uncontained rows on read) before publishing `checkpointed` while keeping the master
open for later leaves. Repeat checkpoints replay idempotently (`already-recorded`) on the exact
same pair, refuse non-monotonic rewinds or divergences on either leg with `checkpoint-not-monotonic`
without mutating `partial-landings.json`, surface `staleEntries` without reading or clearing final
`post-landing-debt.json`, clear `contract.stale_entries` on clean checkpoints, and permit monotonic
(including same-pair) promotion to `completed` once no open non-abandoned leaves remain. A
checkpointed series retains `integration_status: "checkpointed"` across a subsequent final
closeout while lifecycle guidance (`worktree_status`) routes an advancing completed closeout to
`integration-pending` and `carryover_done` checks the current closeout pair. Once a series contract
records `integration_status` `completed` or `checkpointed` (or a leaf records `completed`),
`worktree_abandon` unconditionally refuses (`abandon-landed-master` or `abandon-landed-leaf`, even
with `force: true` or `Completed` task status) and directs the caller to `worktree_cleanup` or
`lifecycle_finalize_task`. Starting or integrating a new leaf refuses with `landing-unrecorded`
until the merged partial increment is synced or acknowledged. A leaf closeout and an ordinary
landing still refuse stale entries; see
[Knowledge System](knowledge-system.md#worklist-validator-and-gate).

### Pre-PR master gate and sync debt propagation

On a standalone `pull-request` series, `worktree_integrate` with `dry_run: true` runs a pure
read-only pre-PR check without writing to the worktree, contract, or scratch. It requires clean
series worktrees (checked with `--untracked-files=all` across `master_full_check`, `worktree_sync`,
and worktree cleanliness probes while preserving `memory.md` exclusions so
`status.showUntrackedFiles=no` cannot hide untracked files) and zero active unintegrated leaf
enclosures, resolves `releaseIntent` (`final`
when every non-abandoned leaf is integrated, otherwise `checkpoint`), validates paired code and
memory ancestry without running `git fetch`, runs the knowledge gate, and checks whether user-layer
`orchestration.qualityGate.masterFullCheck` is enabled. When disabled, it returns
`masterFullCheck: {enabled: false, state: "disabled"}` while still enforcing the knowledge gate.
When enabled, it requires a configured `repositories.<id>.certificationProfile` and a matching
full-mode attestation produced by `python -m agents_remember.cli.master_full_check` under the
series's outside scratch (`master-full-check/`); a `checkpoint` attestation never satisfies a
`final` release. On a local closed series, `worktree_integrate` enforces the same toggle.

For explicit checkpoint routes (`master_full_check --intent checkpoint`,
`worktree_checkpoint_landing`, and `worktree_record_landing` with `checkpoint: true`), the
landing-chain proof may apply a paired upstream-verified base cutoff
`B = (series.code_base_commit, series.memory_base_commit)` without running `git fetch`: `B` is
admitted only when both sides are readable, descend into the landing tips, and lie on the verified
official line (falling back to local `source_branch` only when `branch.<source>.remote` and
`branch.<source>.merge` are both proven absent; readable off-upstream `B`, broken tracking
configuration, or a missing tracking ref withholds the cutoff and falls back to the full chain
proof, while Git read errors refuse directly). Under an active cutoff, covered historical leaves
must form a validated joint ordered prefix (preserving duplicate nonempty pair rejection and joint
empty membership), and the incoming interval above `B` is proved separately on each side
(including explicit step `0` from `B` into the first pending leaf's base and boundary proof for
straddling leaves, with zero foreign commits or forged merges admitted above `B`). Final and
recorded-final (`checkpoint: false`) routes never use the cutoff and retain the full historical
chain proof unchanged.

When `worktree_sync` targets a repository's default branch (either `sync_source="repository-default"`
or a contract-line sync whose source branch is the repository default) and that branch configures a
Git upstream, local commits ahead of or diverged from upstream on either the code or memory side
refuse before mutating the worktree with `sync-source-unpushed`. Repositories without a configured
upstream remain allowed. A `sync_source="repository-default"` pass leaves the contract's recorded
base pair unchanged by design; on an atomic series, `atomic-series-source-pair-incomplete` names
the exact lagging leg(s) and emits follow-up `nextArgs` without `sync_source`. See
[Worktrees](mcp-tools.md#worktrees) for atomic-series cancel release (`reconciling` to `vacant`),
adopted already-committed merge validation, and ref-based cancel recovery rules.

After a sync completes, `worktree_sync` evaluates code and memory-only (`onboarding/<path>.json`)
changes against the synced base for stale realization and proof entries, persists unresolved entries
atomically to `<contract_dir>/.ar-sidecars/sync-stale-entries.json` (preserving prior unresolved entries across
`already-current` or `skip` syncs), surfaces them in `memoryRepairDebt.staleEntries` (capped inline
with the full list in the detail log), and feeds them into fresh follow-up leaf worklists until
repaired and current at the leaf's base pair.

## Terminal Cleanup

The enclosure contains canonical live evidence, so final cleanup cannot delete it merely
because task status says completed. The terminal operation must:

1. prove the exact operation generation terminal;
2. archive the canonical manifest and operation journal outside the deletion target;
3. read back and verify the exact archive bytes;
4. publish the [archive record](../concepts.md#archive-record), the receipt that the archive was
   read back, and move the enclosure locator to its terminal state;
5. only then delete worktrees, merged branches (proving each branch's exact OID against
   `refs/heads/`-qualified target or kept-line refs and deleting via checked-out-guarded,
   OID-bound `git update-ref -d` so concurrently moved or checked-out branches are refused rather
   than force-deleted), disposable reports, and the enclosure.

Publishing and reading back the bytes of the archive and of its record does not switch routes by
itself. Until the enclosure locator advances, the live enclosure locator remains authoritative and
an identical accepted `worktree_cleanup` or `worktree_abandon` retry reuses those exact bytes to
finish publishing the terminal state of the enclosure locator. Only an enclosure locator in the
state `terminal-archived` makes the generation archive-ready; that state does not prove that
worktrees, branches, reports, and the enclosure were all removed or that terminal contract truth
was published. After that transition of the enclosure locator, the same disposition retries until
`worktree_status` reports cleanup-completed or abandoned, always using its archived
`cleanupArguments` and exact `nextArgs`. Active or ambiguous evidence is never collectable. After
cleanup, the absence of the enclosure is accepted only when the exact external archive, its record
and surviving contract truth prove deliberate deletion.

A task can get a successor at the same address: `task_reopen` reopens it, or an abandoned task is
started again. The worktree contract of the ended task is then the predecessor: `task_reopen` or
`worktree_abandon` left it in a state that admits a restart, and its bytes at the contract's
address are its tombstone. `task_reopen` resets `stale_entries` on the contract. On an atomic
series reopen, it also validates prior-generation `post-landing-debt.json` and
`partial-landings.json` sidecars under CAS (refusing invalid sidecars), archives their exact bytes
under `<task_root>/notes/reopen-sidecars/<timestamp>/`, and clears them legacy-first before
publishing the tombstone contract. When a cleaned series re-cuts a retired branch onto an advanced
source tip, `task_reopen` advances that leg's base commit and appends one deterministic
`reopen-recut` `sync_log` step for re-cut legs only (never reconstructed or retained legs),
creating branches via zero-old CAS `update-ref` on `refs/heads/<branch>` and rolling back on
failure via atomic sidecar restoration plus checked-out-guarded, OID-bound branch deletion
(preserving concurrently moved refs and reporting incomplete rollback explicitly). Uncleaned
completed masters — including uncleaned standalone PR-landed masters (`integration_strategy: "pr"`,
`integration_status: "completed"`, no commanding sprint) — are collected through cleanup before
reopening, and `dry_run: true` propagates cleanup-preview refusals while planning retiring sides.
The successor needs the terminal proof above and that exact predecessor contract, both checked
under one short compare-and-swap; for an advancing re-cut series tombstone, terminal archive
authority verifies the tombstone deterministically by exact recomputation and immutable
archived-landing-to-new-base commit ancestry without reading live refs, so later source-branch
drift never causes `terminal-archive-contract-mismatch`. The manifest of the successor's enclosure
keeps the link to the archive of the predecessor. Once the successor is reserved, its publication
replaces, in one step, exactly the accepted tombstone bytes at the stable contract address. A
repeat that finds the successor's accepted bytes already there changes nothing; any other bytes
found there refuse.

## Approval Boundary

Implementation approval is not commit approval. Preview the applicable worktree operation first.
Routine closeout and landing of a leaf inside a master—including a leaf of a standalone master—may
proceed under the standing series authority recorded for the Manager when its prerequisites hold,
or under another authority that you delegated for the master and that its task document records. A
standalone task that is not a leaf of a master, the final landing of a master, and the approval
gates that only you decide (`integration-approval`, `push-approval` and `cleanup-approval`) still
need your explicit decision. An approval does not lock a task document, and it does not replace
the recovery of an operation.

## What the Result Blocks Say

Delivered against reviewed: after a closeout or a landing has committed, the answer of
`worktree_closeout_apply` or `worktree_integrate` says
whether the code and the memory that were delivered are exactly what the task's latest recorded
review showed: the same, different (and on which side), or no review was recorded. It never
blocks.

Sync movement: after a `worktree_sync` has changed a task's code or memory, the answer of
`worktree_sync` and the review page say that the latest recorded review was made before the sync, and offer to record a new one. It
never blocks. A closeout does not read the recorded route review either; see
[Closeout And Recovery](#closeout-and-recovery).

What they do not say: both compare trees, not branch history. A rebase, cherry-pick or revert
that ends in the same tree reads as the same. How a branch got there is not measured.
