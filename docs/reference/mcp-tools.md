# MCP Tool Reference

The tool server `agents-remember-mcp` serves the tools of this page to a harness. Every tool has
one row below, and the sections follow the groups of the tools. The last column names the main
arguments of a tool, not every argument; the tool server serves the full schema of each tool,
compacted losslessly on the wire (stripping schema-level `title`, `default: null`, and top-level
`$defs` model descriptions while preserving runtime validation). A role-bound
`agents-remember-task` server serves only that role's canonical allowlist
(`ROLE_TOOL_ALLOWLISTS[role]`), and a server with an unreadable role binding fails closed to
`server_info` only.

A tool that takes `dry_run` previews with `dry_run=true`. The default of `dry_run` differs from
tool to tool, so name the value in the call. A tool that works on one code repository takes a
`repo_id`, which must be an id under `repositories` in the settings file.

An agent searches the code with the tools of its own harness.

The instructions of the roles in the skill `l-01-agent-lifecycles` tell a role agent which tool
to call at which step and what must hold before the call. The
[curation operation](https://github.com/Foxfire1st/agents-remember/blob/main/skills/l-01-agent-lifecycles/operations/curation.md)
orders `memory_quality_check` and `curator_coherence`, and the
[closeout operation](https://github.com/Foxfire1st/agents-remember/blob/main/skills/l-01-agent-lifecycles/operations/closeout.md)
orders `worktree_closeout_preview` and `worktree_closeout_apply`. A role agent calls a tool
directly; a chat outside Agents Remember is refused `caller-has-no-binding`. The
[Skills reference](skills.md) lists the instruction files, and
[Tool details](../tool-details.md) holds the longer explanation of some tools.

## Tool answers

A tool answer holds the outcome, what the caller needs for its next step and, when the result is
larger, `log`: the place of the file that holds the whole result. An answer is bounded at 1,500
tokens, or at the lower bound of its tool; a few tools have a higher bound of at most 4,000 tokens,
and `knowledge_read` one of 5,000 tokens.
A list in an answer is cut at 20 entries, or at 10 in a status answer, and carries its count. An
answer over its bound arrives as a short form of at most 400 tokens. If the recorded result's
path cannot fit after the other droppable fields are removed, the full path and final hint remain
and the short form exceeds 400 tokens. It always holds `overflow: true` and `answerTokens`.
It keeps `ok`, `code` and `buildCurrentness` where the answer has them. When the whole result
was recorded, `log` gives its exact path. Otherwise the answer carries `resultKept: false`
and includes `logError` when a logging error is available.

The shared guard selects a row by tool name and the reply's top-level Boolean `ok`.
When its validator refuses, `knowledge_integrity_check` replies with `ok: true` and
`state: refused`. The guard considers only fields present with their declared type in the
validated whole result. Each fitting field keeps its whole value and type, including
any nested object, map or list. The table lists fields in priority order. Fields are strings
unless the table gives another type.

| Tool | Wire `ok` | Declared fields |
| --- | --- | --- |
| `memory_carryover_plan` | `true` | `state`, `next.summary`, `counts` (map from names to integers) |
| `memory_carryover_plan` | `false` | `nextAction`, `message` |
| `knowledge_integrity_check` | `true` | `state`, `validation.candidate`, `bases` (list of strings) |
| `knowledge_write` | `true` | `state`, `counts` (map from names to integers), `reportPath`, `problemCount` (integer), `violationCount` (integer) |
| `memory_quality_check` | `true` | `status`, `checklistStatus`, `qualityChecklistStatus`, `closeoutReady` (boolean), `curatorActionableCount` (integer), `knowledgeGate.state`, `knowledgeWorklist.state`, `reportPath` |
| `memory_quality_check` | `false` | `status`, `nextAction`, `checklistStatus`, `qualityChecklistStatus`, `closeoutReady` (boolean), `curatorActionableCount` (integer), `knowledgeGate.state`, `knowledgeWorklist.state`, `reportPath` |
| `memory_init` | `true` | `git.repairAttempted` (boolean) |
| `memory_init` | `false` | `memoryRoot`, `initialBranch` |
| `curator_coherence` | `true` | `state`, `action`, `candidatesPath`, `preparedBindingDigest`, `candidateSetDigest`, `closeoutReady` (boolean), `recordPath`, `reportPath`, `recordDigest`, `nextAction` |
| `curator_coherence` | `false` | `code`, `state`, `action`, `nextAction`, `reportPath` |
| `worktree_record_landing` | `true` for `recorded`, `would-record`, `already-recorded`, and `checkpointed` | `state`, `next` (object with `summary` and `tool` strings), `staleEntries.count` (integer), `staleDocuments.count` (integer), `staleEntries.record` (list of up to 20 strings) |
| `worktree_record_landing` | `false` | `state`, `code`, `summary`, `ruleTotals` (object with `totalFindings` integer and `byCode` count map) |
| `worktree_integrate` | `false` | `state`, `code`, `summary`, `ruleTotals` (object with `totalFindings` integer and `byCode` count map) |
| `worktree_checkpoint_landing` | `false` | `state`, `code`, `summary`, `ruleTotals` (object with `totalFindings` integer and `byCode` count map) |

Fitting outcome and next-action fields appear before the locator. Counts and other selected
fields follow it. If a declared value cannot fit whole, the guard omits it and, when there is
room, adds its name and measured size to `cut.omittedFields` as `field` and `sizeTokens`.
A fitting omission keeps its place before the guard considers the next declared field.
`droppedFields` still counts omissions when their names and sizes cannot fit. The guard fits
`error` first, then `warning`, then other numbers, booleans and short texts as space permits.
Error and warning texts are limited to 600 characters and shortened further to fit the token
budget. `errorCut` and `warningCut` mark shortened text. When no warning text fits,
`warningCut` still marks its presence in the whole result.

Every cut answer ends with one last field, `cut`: it says that the answer was cut and names the file
that holds the whole result (`log`), with `readIt` telling the reader to read the rest there. Where
nothing was recorded, `cut.log` is `null` and `cut.why` names the reason, so no reader is sent to a
path that holds nothing.

The `read_ar_files` tool defines its own short-answer fields.

`worktree_status` replies with `lifecycleOperationCount` and saves the full `lifecycleOperations`
list in the file named by `log`. For a queued or running direct landing, `runningOperation`
is one sentence naming its kind, generation and state. The answer size guard keeps this
compact line in the short form.

A worktree, closeout or landing answer names the state reached and the next call in `nextTool`
with `nextArgs`. A refusal that follows from the state of a task answers `ok: false` with the
state's own sentence, a `code` and the one following call. A dry run that names blockers answers
a blocked state. Core refusals across six families (`role_message`, `task_doc` review/route-review,
`worktree_sync` conflict/choice states, `knowledge_write`/`memory_quality_check`,
`worktree_closeout_*`/`curator_coherence`/`worktree_operation_control`, and `retire_child`) also
append a Poka-Yoke `See skill://agents-remember/skills/l-01-agent-lifecycles/...#<anchor>.` pointer
in their guidance text (`nextAction`, `detail`, `summary`, `guidance`, `refusalDetail`, `notes`, or
raised error text) so callers can open the exact recovery procedure on demand.

Every tool carries the annotation `readOnlyHint`. It is `true` for the six tools that only read:
`server_info`, `read_ar_files`, `knowledge_read`, `knowledge_integrity_check`, `worktree_status`
and `worktree_closeout_preview`. It is also `true` for `render`, one of the explainer's tools
below, which writes only its run files and the task's next revision. It is `false` for every other tool, so a harness
that asks before a write can tell the reads apart.

## Server and context

| Tool | Purpose | Main arguments |
| --- | --- | --- |
| `server_info` | Report the resolved configuration: the build, the roots, the allowed repositories, the way the calling [thread](../concepts.md#thread) is served, a summary of the running tool servers and dashboards (how many run, how many run an old build, how many of each role, and the newest five, with the whole list in the call's record), and, on the tool server of a role agent, the tool server name and the agent binding. It does not list the tools. | none |
| `context_packet` | Where the caller works and what needs action: the roots, the task, action lines only when needed, the serving build commit and the pair's two commits. | `repo_id`, `include_drift=false`, `include_freshness=false`, `task_context` for a task |
| `read_ar_files` | Name which knowledge governs up to 20 paths. Compact replies keep each path, its existence and card status where applicable, and the `brief` pointer and saved freshness where available. When space permits, the reply can also give the governing card's memory-worktree location, record counts by state, action-asking records by ID, kind, state and card heading, and overviews once per call, nearest first. `openWeaknesses` and `dependentDocuments` count items per path when shown and are omitted at zero. For eligible files with recorded knowledge, a fuller short answer of the file's [brief](../concepts.md#brief) can include rule titles, state, proof, anchors and text, open weaknesses with their sentence, standing documents and families as space permits. The answer points to the brief for omitted content and reports whether a saved brief is missing, older or of unknown freshness. The next write covering the file or folder renews it. Read source, card and overview text with your own tools. | `repo_id`, `files` (a list of paths), `task_context` for a task |
| `runtime_install` | Install or refresh the files that the package owns in the coordination root; safe to run again. The install mirrors the packaged documentation into `<coordination-root>/docs/`, creates the folders for tasks, memory repositories, worktrees, notes and logs, and creates `<workspace-root>/.agents-remember/role-executions/`. Leftover provider folders from earlier installations are reported without reading or deleting them; `agents-remember removed-stores` removes them. The tool server serves the skills as resources from the package. The `host` part installs or updates the host that the `paseoRuntime` block of the settings file names and reports the outcome and an owed restart; the install never writes that block, names a missing block and never restarts a running host. With `dry_run=true` the install changes nothing. **Preserves** user data (`<coordination-root>/memory-repos/`) and **replaces** the managed documentation (`<coordination-root>/docs/`). `experiment` selects an experimental install for one call and is never a setting. | `dry_run=false`, `include_benchmarks=false`, `experiment`, `reconcile_shared_held_stores=false` |

When the [route index](../concepts.md#route-index), the generated file `overview.index.json` that
lists the files of a route that have a card, does not list a file but the file's card exists,
`read_ar_files` serves the card. The answer then says `routeIndexStale` and names
`route_index_refresh`, which repairs the index.

With the `task_context` of a task, `read_ar_files` reads the code worktree and the memory worktree
of that task. Every answer names whose worktrees it read: `worktreeScope` is `leaf` for the
worktrees of a task, or `official-line` for the checkouts of the code repository and the memory
repository themselves that the settings name; `sourceRoot` and `memoryRoot` name the two folders.

A card whose Markdown half is absent is still read from its entry half, the file `<path>.json`
beside it: the row names that file, its `cardStatus` says `sidecar-only`, and the answer sets no
`routeIndexStale`, because the route index lists a source whose card has only its entry half as
covered. The row's `cardState` is the card's currentness.

[Tool details](../tool-details.md) lists the answer fields of `server_info` and
`runtime_install` and explains each argument of the install.

## Memory

| Tool | Purpose | Main arguments |
| --- | --- | --- |
| `memory_init` | Initialize (or repair) the memory repository of a code repository. Its `knowledge` block reports `not-recorded` (no authored records), `recorded` (records present, with the exact identity) or `unusable` (a partial index, with its code, detail and next action). The `datasetPath` names the derived index; its existence does not prove an authored knowledge foundation. The call writes the layout marker `knowledge/layout.json` when it creates the memory; never create the marker by hand. | `repo_id`, `dry_run=false`, `initialize_git=true`, `initial_branch` |
| `memory_quality_check` | Closeout memory-quality checks; the bounded inline answer includes `blockingByRule` (and `blockingByRuleTruncated` when capped) grouped across the full blocking population before the inline `blocking` slice, plus compact `knowledgeGateSummary` and `knowledgeWorklistSummary` counters whenever those blocks were computed, while the full logged result includes the full `knowledgeWorklist` and exact-tree `knowledgeGate` blocks (including optional `formalGate` when formal verification applies: pre-review reports `pending_reviewer_replay` non-blockingly while still blocking on failed/stale claims or missing `proofRequiredTargets`). A full contract-scoped call atomically replaces `<enclosure>/reports/curator-memory-quality.md` and its attestation `curator-memory-quality.json`, combining quality findings, current-addition coverage, route-index preview, drift candidates and report-only evidence. The persisted change-to-knowledge worklist is a separate artifact. | `request={"mode":"sync", "repo_id":..., "checks":..., "detail_limit":50, "contract_path":...}`; use `mode:"start"` for async admission and poll only with `mode:"poll"`, `repo_id`, `run_id` and, for a candidate run, the same `contract_path` |
| `citation_fix` | Regenerate anchored citation ranges in an admitted memory scope; preview synchronously or in the shared background run registry. On converted runs (including when `ok` is true), the inline status answer carries compact `authoringSummary` counters, bounded `rewrittenSidecarsSample` (capped at 12, with `rewrittenSidecarsTruncated` when capped), and — whenever judgment-required stale references remain — `judgmentByFile` (sidecar path to count, ref numbers and reasons), `judgmentFileCount` and optional `judgmentByFileTruncated`. Ambiguous anchors, renames and deletions remain Curator work. | `repo_id`, `contract_path`, `document` or `documents`, `dry_run=false`, `mode="sync"`; preview with `mode="start", dry_run=true`, then `mode="poll", run_id=...` with the same repository and contract and no selectors |
| `citation_note_revision` | Revise the note of one sidecar reference in a task's memory worktree, preserving targets, anchors and other references. Refuse a stale sidecar digest, missing key or empty note. | `repo_id`, `contract_path`, `card`, reference number `reference`, `note`, `base_digest`, `dry_run=false` |
| `route_index_refresh` | Regenerate the [route indexes](../concepts.md#route-index), the files `overview.index.json` that list the files of each route that have a card, to match the cards under `onboarding/`. **Writes** into the memory root it resolves. | `repo_id`, `dry_run=false`, `contract_path` |
| `memory_baseline_status` | Report drift and Git attribution/cache observations for adopting a memory baseline. | `repo_id` |
| `memory_baseline_adopt` | Adopt a memory baseline and refresh the computed cache `memory.md` (gated on clean/accepted drift). | `repo_id`, `accept_drift=false`, `source_branch`, `work_branch`, `dry_run=false` |
| `memory_carryover_plan` | Plan the [carryover](../concepts.md#carryover) of the richer cards and knowledge records of a source branch into the memory worktree of an open task that is started for the carryover, after the branch's code has landed. The plan writes nothing. | `repo_id`, `contract_path`, `source_memory`, `official_code_ref`, `source_code_ref`, `old_base`, `replace_existing=false` |
| `memory_carryover_apply` | Apply an approved carryover plan in the memory worktree of that same task once the branch's code has landed on the official line. | the arguments of the plan, `intent_note`, optional `include_review_required` |

The guide [Onboard an existing repository](../guides/onboard-existing-repo.md) describes the
steps around `memory_init`.

`memory_quality_check.request` is exactly one shape. `sync` and `start` accept repository,
scope, checks, and detail fields; `poll` accepts only `mode`, `repo_id`, `run_id` and `contract_path`. Do not resend
start fields while polling, even when their values equal defaults: a poll that carries a field
of a start, such as `checks`, is refused before the tool looks up the run. A unique start at capacity returns
`capacity-reached` without a `runId`; poll or wait for active work, then submit a new start request.

`memory_quality_check` carries an optional `contract_path`, the path of a task's
[worktree contract](../concepts.md#worktree-contract), inside its `request` of the mode `sync`
or `start`; `citation_fix` and `route_index_refresh`
take it directly. With it, they act on the task's memory worktree against that
task's code. A wrong repository or absent worktree refuses rather than acting on
the memory repository. The response identifies the measured `onboardingRoot`.

An unscoped quality check or route-index preview reads the memory repository. Unscoped
citation repair and route-index writes have only the narrow pre-baseline admission described below: the configured memory root, no adopted
baseline and no linked memory worktree. `citation_note_revision` requires a task's
contract. Use the task's contract for candidate work.

Only a full task-scoped sync/start `memory_quality_check` request writes the
[Curator's checklist](../concepts.md#curators-checklist). It reports
`curatorActionableCount`, the **raw** `qualityChecklistStatus`, and the combined `checklistStatus`; the
Curator reruns it until the actionable count is zero and the raw status reads `ready-for-closeout`. The
combined field is rewritten to `coherence-required` only when the
[coherence record](../concepts.md#coherence-record) is then missing or stale. `curator_coherence`
renews the record with the actions `prepare`, `publish` and `validate`, in this order; `validate`
(`state="valid"`) and live pre-closeout `status` (`state="current"`) return `closeoutReady: true`
directly once validation passes, so the caller stops after `validate` without re-running
`memory_quality_check` unless code or memory changed (or coherence assessments were recorded to
render into `<enclosure>/reports/curator-memory-quality.md`);
[Tool details](../tool-details.md#curator_coherence) names the fields of each action's `request`.
Subset checks and unscoped checks do not create that artifact. The checklist is
outside both Git worktrees, replaces its predecessor instead of accumulating timestamped files,
and `worktree_cleanup`/`worktree_abandon` remove its reserved `reports/` directory with the
enclosure. Dirty-source and real-commit residuals remain listed separately so the pre-commit loop
does not fabricate closeout metadata.

The checklist also lists the invariants that have no proof. That list is information and not a
gate; the answer carries its length as `invariantsWithoutProofCount`.

A check on a task reports an entity row that cites a path the task's code candidate lacks. The
finding is actionable and names the catalog file, the row and the path.

Use `citation_fix` first for matching content at stale same-path citation anchors. When it refuses
a correct input, the Curator follows the
[same-tool ladder for a refused correct write](https://github.com/Foxfire1st/agents-remember/blob/main/skills/l-01-agent-lifecycles/reference/refused-write.md)
of the skill, only for that refusing tool and input class; permission decisions and product
guards remain stops.
`citation_fix` with `repo_id`, the `contract_path` of the task's worktree contract and
`dry_run` true or false authors supplied card citation tables
and re-records blob/range anchors whose content still matches at the same target path.
It does not relocate a symbol into another file. Cross-file moves, renamed or deleted targets
and stale or ambiguous references remain Curator reconciliation work. `contract_path` is
the ordinary write route of a task; a worktree contract that names the memory repository itself
is refused.
The only unscoped admission is the configured memory root before baseline
adoption, with no linked memory worktree; the repository and resolved root must
match its settings. Other unscoped calls refuse and name the task route.

The guides [Adopt existing memory](../guides/adopt-existing-memory.md) and
[Carryover from a branch](../guides/carryover-from-branch.md) describe the baseline and the
carryover.

<a id="knowledge-operations"></a>

## Knowledge

| Tool | Purpose | Main arguments |
| --- | --- | --- |
| `knowledge_read` | Read one of 12 views of a converted memory snapshot (`source_context`, `invariant`, `family`, `record`, `records`, `impact`, `search`, `weakness`, `dependent`, `writers`, `consolidation_proposal`, `curation_bundle`). `records` returns verbatim full record text (up to 25 `recordIds`, up to 20 per page inside the answer bound); `impact` (`files`/`folder`) and `search` (`query`/`kinds`) return text-bearing rows (`impact` compact unless `compact=false`); `dependent` is compact unless `compact=false`; `record(compact=true)` bounds a large record inside the answer bound; `writers` returns bounded aggregates by role, harness and model with revision counts and the path to the complete report; `consolidation_proposal` proposes families and attached unaffiliated rules; `curation_bundle` publishes the content-addressed pre-curation diff-to-worklist JSON/Markdown pair for a leaf contract and answers its digest, trees, counts and both paths. `source_context`, `invariant`, `family`, `record` and `weakness` return structured metadata, locations and relationships. Auto-pairs the code tree from `repo_id`, `contractPath`, or `memoryRoot` (`repositoryRoot`/`codeTreeId` override). The short answer of `read_ar_files` carries a source file's rules. | `memoryRoot` (optional when `repo_id`/`contractPath` names the tree), `view`, `limit=32`, `continuation`, pairing overrides (`repo_id`, `contractPath`, `repositoryRoot`, `codeTreeId`), view selectors (`sourcePath`, `files`, `folder`, `query`, `kinds`, `invariantRevisionId`, `familyRevisionId`, `recordId`, `recordIds`, `masterId`), flags and filters (`compact`, `weaknessKind`, `includeClosed`, `staleOnly`, `standsOn`) |
| `knowledge_write` | Plan or write the [hand-off list](../concepts.md#hand-off-list) that a Curator gives it, through the one writer of knowledge files, which `agents-remember knowledge-ingest` and `agents-remember knowledge-bootstrap` also use. Without `commit` it plans and validates; with it, writes knowledge files and makes no Git commit. The answer names the whole report and all refusals, and its `notes` say what the write took but the caller should know, for example a revised invariant that has no title. When `state` is `refused`, `notes` also carries a `See skill://.../reference/curator/publication-report.md#read-the-ingest-report-before-claiming-publication.` pointer; an `invalid-input` refusal appends `See skill://.../reference/refused-write.md.` to `refusalDetail`. | `contractPath`, `handoff` + `handoffName` or `handoffPath`, `authorizationRef`, `commit=false`; for a [foundation wave](../concepts.md#knowledge-foundation), a write that belongs to no task, `repoId` + `wave`; for a crossing, a master's crossing sync or structural merge that parked before its merge commit and opened a history file, the master's `contractPath` + `crossing` |
| `knowledge_diff` | Name the changed records of two memory trees beside a caller-readable report holding the whole comparison: the two trees, counts by kind, changed records, report location. | `memoryRoot`, `beforeRevision="HEAD"`, `afterRevision`, `recordId`, `path` |
| `knowledge_integrity_check` | Validate a memory tree: `validation.ok`, refusal/report counts, rule counts and bounded violations. With `contractPath`, use the task's code and memory worktrees and return its latest persisted worklist; no semantic judgment is inferred. | `memoryRoot`, `codeRoot`, `baseCommits`, or a task's `contractPath` |

A `knowledge_read` with the view `source_context` and a `sourcePath` also lists every family
whose route is the path's directory or one of its ancestors. It lists such a family even when the
file realizes none of the family's members.

`knowledge_read` answers a large selection in pages, and each page stays within one token
threshold. The answer then carries a `continuation`. A call that passes the `continuation` back
resumes the same selection at the same memory tree, until every row has been returned once.

The views `invariant` and `family` accept the text ID of a record in `recordId`, beside the
revision IDs. `recordId` and `recordIds` accept text IDs (`INV-…`, `FAM-…`, `ASM-…`, `PPK-…`,
`FCL-…`, `WKN-…`, `DPD-…`).
The view `record` answers one record of any kind: its state, its links with the
state of each target, the records that link to it, its [judgment rows](../concepts.md#judgment-row),
and — when formal verification applies — bounded `formalEvidence` (shared with the review page)
and `formalStatus`.

`knowledge_read` automatically pairs the code checkout from `contractPath` (leaf enclosure),
`repo_id`, or `memoryRoot`, and observes the working tree when uncommitted edits exist; pass
`repositoryRoot` and/or `codeTreeId` (`"working-tree"` or a tree/commit hash) to override.

The view `records` batch-reads verbatim full text for up to 25 requested `recordIds`, paginated at
up to 20 records per page inside the answer bound without trimming statements. Each record returns
its statement, conditions, exclusions, standing, realizations, proofs and families, naming stale
anchor paths inline whenever `stale > 0`, plus `formalEvidence` / `formalStatus` where formal
claims apply.

The view `impact` accepts `files` (list of repo-relative paths) and/or `folder`, deduplicates live
invariants across the scope, groups them by live family with family guarantees and out-of-scope
`familySiblings`, includes open weaknesses, standing dependent documents, and bounded
`formalEvidence`, `formalClaims`, `formalAssumptions`, and `formalIncomplete` when formal records
touch the scope, and trims statements past 80 words with a pointer to `records`. `compact` defaults
to `true` for one-line-per-rule output; pass `compact=false` for full guarantees and
`familySiblings`.

The view `search` runs deterministic SQLite FTS5 keyword search over live records using `query`
(defaulting to `kinds=["invariant", "family", "weakness"]`, expandable across live non-history
kinds including `assumption`, `proof_package`, and `formal_claim`, with optional `files`/`folder`
scope and `compact=true`).

The view `dependent` lists standing dependent documents (filterable by `sourcePath`, `staleOnly`,
and `standsOn`). Rows are compact by default (id, document, state, deferral conditions,
confirmation summary and moved-link count) for bounded closeout triage; pass `compact=false` when an
evidence receipt requires full moved-link and unverifiable rows.

Retrieved claims guide inspection and never substitute for reading source code or running tests;
reserve native file opens for source code, tests, briefs, cards and any record detail not carried
by `records` or `impact`.

The view `writers` answers one table of how each writer did, counted from the selected memory
tree. A row names a writer by the role, harness and model of its
[stamp](knowledge-system.md#state-writer-and-review) and counts that writer's revisions: `written`;
of them `reviewed` (reviewed or consolidated); `laterChangedByAnother`, where a later revision of
the same record carries another seat's stamp; `laterChangedWriterUnknown`, where a later revision
changed it but a seat on either side is unknown, so the change is not counted as another writer's;
and `retired`, the revision that was live when its record was retired. A revision without a stamp,
such as an earlier revision of a record written before stamps existed, counts under the writer
`unknown`. The answer holds at most 20 rows, most revisions written first, with the totals of
writers, revisions and records. Its `report` names a file that holds every row and, for each
number, the revisions behind it as `<record>@<revision>` (`<record>@<first>..<last>` for a run of
revisions that no file names). Five more columns count a Consolidator's work, per writer of the
revision that a [consolidation task](../roles.md#a-consolidation-task) read:
`consolidationKept`, where that revision reads consolidated without a new one, also where only its
card entries changed; `consolidationCorrected`, where the Consolidator wrote a successor;
`consolidationMerged`, where the record was retired and a successor names it, which a split is
too; `consolidationRetired`, where it was retired without a successor; and
`consolidationUnresolved`.

The view `consolidation_proposal` proposes the list of a consolidation pass, in one of three ways:

- `masterId` names a finished master by the id its tasks share. The
  answer holds the families with a rule of which that master's tasks wrote a revision or changed
  the realization or the proof, and the rules in no family of which they did so. A rule that a task
  only read is not counted.
- `recordId` names a family, or `sourcePath` a folder: that family, or the families with a member
  realized under that folder.
- With nothing named, the families in the order of their last consolidation, oldest first.
  Families never consolidated come first, in the order in which their records were first
  committed.

Each proposed family comes with the rules in no family that are realized in the files where its
members are realized. Naming more than one of the three is refused. The answer holds the ids and
counts of the first families; its `report` names a file with every proposed family and its rules.
Whoever creates the task writes the chosen list into the task document's `consolidationList`.

The view `curation_bundle` publishes the deterministic pre-curation diff-to-worklist pair for one
leaf:

- `contractPath` names the leaf's series contract. A missing or non-leaf contract is
  `invalid-input`; the leaf's recorded `memory.base_commit` must be readable and an ancestor of its
  memory candidate.
- The call captures the code worktree into a scratch object store (no `.git/objects` write), reads
  the recorded memory base (an unconverted base is converted without the runtime base cache),
  captures the memory worktree, and runs the same worklist the gate computes -- so its items and
  `worklistDigest` agree with `agents-remember knowledge-worklist` and `knowledge_integrity_check`.
- It writes `knowledge-curation-bundle-<16hex>.json` and `.md` under `<enclosure>/reports/` (or the
  day's detail folder for a caller outside an enclosure), where the 16-hex prefix is the bundle
  digest. A pair already on disk with the exact bytes is reused; a stale or partial pair is
  replaced atomically, and an over-budget pair is refused with no file left behind.
- The lossless JSON holds `invariantCatalog` and `familyCatalog` (each record's prose,
  `recordPath` and candidate-first lifecycle `status` once; `familyCatalog` entries also emit
  `baseMembers` whenever the candidate family's member set differs from base `K_B`, omitting it
  when unchanged), one `linkedItems[]` record per
  touched/stale worklist item with its anchors (including prior-pass `added`, `retired`, and
  `reanchored` entries) and ordered `hunks[]`, `unexplainedHunks[]`,
  optional `formalImpact` and `formalImpactSummary` when formal records or `proofRequiredTargets`
  apply, and a separate `obligations` projection covering non-invariant worklist kinds with `recordPath`,
  action cues, and JSON-only `standsOnTargets` on non-stale `changed_document` dependent items,
  stale sidecar reference anchors (`repairableDocuments` vs `judgmentDocuments`, with
  `bySidecar[].judgmentAnchors` bounded at `20` per sidecar and `200` total), due or orphaned
  deferrals, and `touchedStaleDependents` (with JSON-only `standsOnTargets` and
  `unresolvableLinks` alongside `unrelatedStaleDependentCount`); if computing
  `obligations` hits an unreadable input, `obligations` degrades with `incomplete: true` and
  `incompleteReason` while keeping core `state: "complete"`, `linkedItems` and `unexplainedHunks`
  intact. `bundleDigest` never covers itself. The bundle byte cap clamps only `diffText`
  (`diffTruncated` on the clamped hunk, `truncationReason: "diff_text_clamped"`), never a catalog
  or item; metadata
  alone over the cap answers `state: incomplete` with `incomplete[]`.
- The companion Markdown is a deterministic, self-contained reading aid over the lossless JSON: it
  inlines invariant prose (capping verbose inline clauses with `records` pointers), family
  guarantees, exact `recordPath` lines, and `[<status>]` / `[whole-file anchor]` badges, collapses
  passive anchors and mechanical-only diff sections, deduplicates repeated hunk diffs upstream,
  places `## Obligations` (with `worklistItemId` on non-invariant items, `judgment refs` numbers
  plus per-anchor target/locator details, `Unresolvable at C (remove or update):` lines plus a
  pointer to JSON `standsOnTargets` on `touchedStaleDependents`, and 25-row section caps) after the
  core diff sections while keeping whole-population counts in `## Summary` at the top, and
  adaptively clamps non-whole-file Markdown diff previews from `4096 B` down to a `1200 B` floor
  under the `45 KB` formatted single-read target (including `NNN: ` line-number prefixes, printing a
  `Single-read budget` summary notice when even the `1200 B` floor exceeds the target; `600 B` fixed
  for whole-file-anchor items) on whole-line boundaries while retaining `worklistItemId` on linked,
  moved, non-invariant and covered file items and exact writer `rowSubject` on covered unexplained
  items (leaving raw SHA-256 hashes and every `hunkSubject` in the lossless JSON).
- The answer carries `bundleDigest`, `gitMeta`, `summary`, `obligationsSummary`, `formattedBytes`,
  `estimatedReads`, `report`, `markdownReport` and `readOn`. The published pair under `<enclosure>/reports/` is the one
  declared artifact exception to `knowledge_read`'s read-only mark; the memory tree, the code
  repository, `.git/objects`, `knowledge-worklist.json` and `<coord>/runtime/` are untouched.

`knowledge_write` takes `status` only as `retired`, to retire a record, and as a decision's own
status words. It refuses an entry, or the fields of a record, whose `status` is `proposed`,
`accepted`, `reviewed` or `consolidated`, and says that the product sets the state. Before resolving
the worklist or reading the derived index, a leaf write validates the hand-off's shape and
vocabulary fail-fast so malformed inputs refuse without incurring worklist or index work. For valid
hand-offs on a leaf contract, `knowledge_write` resolves `<enclosure>/knowledge-worklist.json` on
demand in memory when absent or stale without persisting the file (`memory_quality_check` and
`agents-remember knowledge-worklist` persist it) while refusing unreadable worklist files. On
updates to existing records, dependent records accept `fields.stands_on_patch`
(`{"keep_unchanged": true, "add"?, "remove"?, "update"?}`, mutually exclusive with `stands_on`) to
re-capture every kept, added, and updated target live at candidate code `C` with base-validated
idempotent reruns, and existing `invariant` and `family` records accept explicit `"keep": [...]` in
`records[]` and `entries[]` (mutually exclusive with re-supplying a kept field; refusing unkeepable
identity, lifecycle, or writer-owned fields, silent omission of stored non-empty base fields, and
retired records without explicit `status`). When a leaf updates an existing base decision or facet
record (excluding `weakness` records, new records, `handoff:` handles, and `raise` marks), a scoped
fail-fast pre-check refuses the write unless `history[]` includes a satisfying `touched_record` row.

Its compact inline answer carries `recordsSummary` (capped at 15, with `recordsSummaryTruncated`
when capped) and actionable `evidenceSummary` on planned/written runs (including `missingSamples`
and `nextAction` for `needs_facet` — including class-level test references — and `unresolvable`
entries, while suppressing bare test-file prose mentions once `proofs[]` records a proof in that
file), whole-population `problemCount`, `problemsByField` and `violationsByRule` summaries alongside
capped `problems`, `violations`, `notes`, `written` and `removed` lists (keeping up to 220
characters per single-side refusal message and tightening to 120/80 characters when problems and
violations appear together or alongside `recordsSummary`/`evidenceSummary` so inline answers stay
within their token bound). It stamps each revision it writes with its caller from the caller's
launch, never from its input
([State, writer and review](knowledge-system.md#state-writer-and-review)).

A task closes its own weakness with the task and a reason, and the reader supplies the code commit from the closing memory commit's `Code-Commit` trailer after closeout or says that the commit comes with the task's closeout beforehand; a closure by another task names a real commit of the code repository.

`knowledge_integrity_check` also answers, in `validation`, an enriched `byRule` summary (capped at
8 rules, refusing rules first, with `pathCount`, sample `paths`, `ruleCount` and optional
`byRuleTruncated`) alongside compacted inline `violations` (a plain list when `<= 10`, or a bounded
`{count, items, truncated}` object when `> 10`) while keeping the full uncompacted violation list in
the detail log. In `routes`, it returns a compact summary of family route state
(`familyCount`, `byStatus`, `routeUnassigned`, `routeless`, and `differs`), and in `worklist`
compact summary metadata (`path`, `digest`, `itemCount`, `state`, `owner`, and `itemsByKind`)
without inlining per-family route rows or worklist items. The full per-family route rows
(recorded routes, suggested routes, and whether they differ) remain in the tool's detail log and
are printed by `agents-remember knowledge-routes`; full worklist items stay in the worklist file
and detail log.

See [Knowledge system](knowledge-system.md) for record/sidecar/history ownership,
worklist and knowledge gate fields, validator, derived index, memory merges and the
reader/review surfaces. The [knowledge command
reference](https://github.com/Foxfire1st/agents-remember/blob/main/skills/l-01-agent-lifecycles/reference/knowledge/commands.md)
lists command callers, timing and examples.

<a id="worktree-lifecycle--closeout"></a>

## Worktrees

| Tool | Purpose | Main arguments |
| --- | --- | --- |
| `worktree_start` | Create or load the worktree contract of a task with its code worktree and its memory worktree; `task_name` is the folder name of the master, `leaf_id` is the id of the task, and `parent_task` names the folder of the master or of the sprint that commands it. A dry run changes no task document, contract, Git ref or worktree; it returns the start preview even for the first task of a master whose own contract does not exist yet. The tool does not read the dependencies that a requirement packet names: tasks start in parallel, and the order of landing is the Manager's decision. | `repo_id`, `task_name`, `worktree_name`, `leaf_id`, `parent_task`, `workflow_kind="light-task"`, `source_branch`, `work_branch`, `memory_choice`, `stale_base_choice`, `dry_run=false` |
| `worktree_enclosure_adopt` | Give one exact readable enclosure that has no [enclosure locator](../concepts.md#enclosure) its locator. The call validates the configured contract/root pair and writes the locator with an audit record; no other tool calls it. Dry-run by default. | `contract_path`, `expected_worktree_group`, nonblank `rationale`, `dry_run=true`, `approved=false`, optional `expected_publication_request_id` |
| `worktree_attach` | Re-attach to an existing worktree contract of a task without changing Git. | `repo_id`, `task_name` or `contract_path`, `leaf_id`, `parent_task` |
| `worktree_status` | Report the lifecycle status of one task by its address, without reading the closeout queue. While the task's enclosure locator is live, the status comes from the enclosure's manifest and [operation journal](../concepts.md#operation-journal), with the controls that can run now. While a direct landing of that enclosure is `queued` or `running`, the answer carries `runningOperation`, one sentence naming the kind, its generation and its state: it is part of the answer the size guard keeps whole, so it reaches the caller even when `lifecycleOperations` is too large to ride the answer. A closeout and an integration run inside their own call and record nothing, so neither ever appears there and polling this tool never reports one as live. Once cleanup or abandon has archived the enclosure, the locator is terminal: the status comes from the archive outside the enclosure, its [archive record](../concepts.md#archive-record) and the worktree contract; it tells `archive-ready` (the archive stands, the contract does not yet record the cleanup) from `cleanup-completed` and returns the archived `cleanupArguments` with the exact `nextArgs` of the retry. It also reports one line when copies of task documents differ from their sources. | `repo_id`, `task_name` or `contract_path`, `leaf_id`, `parent_task`, `caller` |
| `worktree_sync` | Pull the moved official line into a live worktree: fetch, merge code, fast-forward or merge memory under the admitted sync plan (passing explicit `--ff-only` or `--no-ff` flags immune to user `merge.ff` / `merge.commit` settings, and checking cleanliness with `--untracked-files=all`), and advance the recorded base pair. With `sync_source="repository-default"` it pulls each repository's default branch instead: the base pair stays unchanged by design, the journal records the resolved branches and pinned tips, and one sync-log entry names the sources, incoming tips and produced heads; resume and cancel use the journal alone, and `continue` refuses with `sync-source-moved` when the default changed. On an atomic series, if a pass finishes while one or both recorded contract bases still lag the official source pair (including after a `repository-default` pass), the call returns `atomic-series-source-pair-incomplete` while keeping activation `reconciling`, names the exact lagging leg(s) (`code base`, `external-memory base`, or `code and external-memory bases`), and emits follow-up `nextArgs` omitting `sync_source` (adding `memory_sync_choice="merge-memory"` when external memory lags). Knowledge merges structurally and is validated; conflicts retain the advertised `continue` / `cancel` route. | `contract_path`, `memory_sync_choice`, `sync_source`, `resolution_action`, `dry_run=false` |
| `worktree_pause` | Pause an atomic master and hand control back to the user; publishes nothing. | `contract_path` |

The lifecycle sets the status of a task document itself. `worktree_start` sets `inProgress`, and
`lifecycle_finalize_task` sets `Completed`. `worktree_abandon` unconditionally refuses any task
whose contract already records landed work: an atomic master with `integration_status` `completed`
or `checkpointed` refuses with `abandon-landed-master` (evaluated before
`abandon-master-not-terminal`), and a leaf with `integration_status` `completed` refuses with
`abandon-landed-leaf`; neither `force=true` nor `Completed` task status weakens this guard, and
the refusal directs the caller to `worktree_cleanup` or `lifecycle_finalize_task`. For an unlanded
leaf, `worktree_abandon` sets `abandoned`. An unlanded atomic master (`integration_status` neither
`completed` nor `checkpointed`) is the exception: its document must read `abandoned` or `Completed`
before the call, or the call refuses `abandon-master-not-terminal` (set the status first with the
`task_doc` operation `set_status`). A master whose work landed through a pull request records that
landing with `worktree_record_landing`, which is what lets the terminal routes read the work as
landed instead of requiring the abandon.

An unrecorded master (`integration_status` neither `completed` nor `checkpointed`) whose task
document is `abandoned` or `Completed` and whose work branch already stands on its
`refs/heads/`-qualified source line may still be abandoned: the call measures that ancestry on
qualified branch refs (so colliding tags cannot spoof it), records `landedWork` as
`{state, branch, line}` in the whole result, and notes in `summary` that nothing of the work is
lost.

Both terminal routes retire each work branch, qualifying local branch names under `refs/heads/` (so
colliding tags cannot match) and deleting merged branches via checked-out-guarded, OID-bound
`git update-ref -d` rather than force-deleting a concurrently moved or checked-out branch. Both
refuse `branch-checked-out-elsewhere` while that branch is checked out in a checkout other than
the task's own two worktrees -- which is where a master's branch normally is, because the
repository's primary checkout sits on it. The refusal names the checkouts; move each of them to
another branch and repeat the call.

A sync that stopped on a conflict continues with `resolution_action: "continue"` after the
resolution is staged. `validate_staged_resolution` calls `_staged_merge_findings` to run
`git diff --cached --check` against each pinned merge parent and match findings by path, staged
line and diagnosis. See [`worktrees/sync_transaction_git/_merge.py`](https://github.com/Foxfire1st/agents-remember/blob/main/mcp/src/agents_remember/worktrees/sync_transaction_git/_merge.py).
The staged check reports whitespace errors and conflict markers on lines that differ from both
merge parents. It checks every staged content file, including files that merged without conflict.
If a Git diagnostic cannot be assigned to one of the changed paths,
the check reports it with the merge parent. When the sync had parked uncommitted work and the
resolution leaves some of it out, `continue` answers `sync-resolution-incomplete` with a report of
what is missing.
The parked copy stays, and the sync finishes only when a later `continue` finds the work resolved.
The continued code-side merge commit runs `git commit -m ...` carrying the `Commit-Check-Pass` stamp when a runnable pre-commit hook exists and `git commit --no-edit` when none does (never `--no-verify`), in its own
process session under `orchestration.landing.commitCheckTimeoutSeconds` (default 900 seconds),
streaming output to a retained log under the Git common directory. If the commit check fails,
modifies a tracked file, or reaches the time limit (ending the process group after a 30-second
grace and stopping or naming any escaped output holders), `worktree_sync` answers
`sync-commit-check-failed` with the hook log path, judged files, any tracked files the hook
modified, and—on a timeout—the time limit and any surviving escaped PIDs; `HEAD`, `MERGE_HEAD`,
and the staged merge stay intact (any hook mutation to the index is rolled back) so the caller can
repair and run `continue`, or end the sync with `cancel`.

Before adopting an already-committed sync head (where `MERGE_HEAD` is absent on `continue`,
automatic resume, or reconciliation) or clearing a journaled `validationRefusal`, `worktree_sync`
validates it against the admitted plan: exact plan-strict parent shape; on memory merges, no
tracked `memory.md`, no leftover Git conflict markers, `crossing-conflict` JSON entries, or newly
introduced open crossing history (`closed: false`), and full knowledge-validator verification
against both pinned parents and the paired code (and full fast-forward validation on memory
fast-forwards, preserving or recomputing `repairDebt` on both plans); and on code merges in
repositories with a runnable pre-commit hook, either a matching `Commit-Check-Pass` trailer for
the exact committed tree and hook (adopted without rerunning the hook) or a passing replay of the
hook in a detached scratch worktree reset `--soft` to the pre-sync head (hookless repositories
admit once parents match). Because index cleanup cannot repair an already-committed merge, an
invalid adopted merge refuses without clearing `validationRefusal` —
`sync-knowledge-validation-refused` for knowledge-validator failures (including marker failures
accompanied by a validator refusal), and `sync-resolution-incomplete` on `continue` or
`sync-git-proof-failed` on resume for tracked `memory.md`, parent mismatch, marker-only failures,
or unverified/failing code commit checks — directing cancellation with `resolution_action: "cancel"`.

A sync that stopped can be ended with `resolution_action: "cancel"`. On a `reconciling` atomic
series, `cancel` transitions activation from `reconciling` to `vacant` (returning
`state: "sync-cancelled"` and `atomicSeriesActivation.state: "vacant"`) only for the exact
selected owner (wrong owner refuses `atomic-series-activation-selected-contract-mismatch`), on a
settled, inactive, or prior-completed cancel outcome (`sync-cancelled`,
`sync-cancelled-no-authority`, `sync-resolution-not-active`, or `sync-already-completed`), and
only when all four live safety guards are clear: no active sync transaction, no pinned authority
refs, no orphaned `.sync/code` or `.sync/memory` work (`sync-orphaned-parked-wip`), and no
unresolved conflicts. This releases `reconciling` both after preflight refusals before temporary
`.sync/*` directories exist (whereas permanent leaf checkouts fail closed if their worktree is
missing or their stash stack cannot be read) and after a prior completed generation
(`sync-already-completed`, omitting `nextArgs` and preserving the completed generation, branch
heads, and `sync_log` untouched); if any safety guard remains active, `reconciling` is kept. Every
rolled-back branch returns to where it stood before the sync, and parked uncommitted work comes
back with rename source and destination paths preserved (`--no-renames`) and executable file mode
bits verified alongside bytes when `core.filemode` is enabled. Work in the tree that the cancel
cannot attribute is saved as binary-preserving patch files (`staged.patch`, `unstaged.patch`,
preserving CRLF and bare-CR bytes with SHA-256 digests in `saved-state.json`) in the task's
scratch folder before it is discarded. Ref-based recovery (when a journal is missing or corrupt)
reconstructs the proven plan, a non-colliding cancel generation number, proven `skip-memory` state,
and owned contract finalization before mutating Git, refusing indeterminate contract-undo or
default-source `sync_log` ownership with `sync-cancel-manual-repair-required`; partial-pin recovery
adopts orphaned parked work, saves unattributable work first, discards owned reapply output
(including owned untracked files), and restores parked work on every complete side before returning
`sync-cancel-manual-repair-required` for the incomplete side. When the sync cannot prove that the
parked work came back, its refusal names the paths, at most ten of them, and the cancel as the way
out. It says not to edit the worktree until the sync is closed.

A sync judges the memory that it adopts before any ref moves, on a fast-forward too. A refusal
names the source line and its violations, and it stays in the journal of the sync:
`worktree_status` and a repeated `worktree_sync` show it.

If the client stops waiting for a sync, look for the `worktree_sync` row in the
[tool log](../concepts.md#tool-log) once the call has ended. The row and its detail record the
outcome. Use `worktree_status` to see the sync's current state.

The `reports/` directory of an enclosure holds evidence that may be deleted; the operation journal
in the enclosure's folder `.lifecycle/` records each direct landing. A lifecycle read takes one of two
ways. While the enclosure locator is live, it reads the enclosure's
`.lifecycle/enclosure-manifest.json` and the journal with its history. Once the locator is
terminal, it reads only the archive outside the enclosure, its archive record and the worktree
contract; it never reads the removed enclosure. Terminal cleanup copies the manifest and the
journal into the archive and reads the copy back, publishes the archive record, and only then may
remove the enclosure with its reports. A lifecycle read never finds the operations of a task
through a task document, a scan of tasks or worktrees, a guessed name, a folder that the caller
passes or a path under `reports/`.

See [Worktrees And Closeout](worktrees-c09.md) for the lifecycle and its gates.

## Closeout and landing

| Tool | Purpose | Main arguments |
| --- | --- | --- |
| `worktree_closeout_preview` | Preview a closeout without changing anything: the changed code paths, the proposed commits and what blocks. The [knowledge gate](../concepts.md#knowledge-gate) judges the exact candidate trees; `knowledge-gate-refused` carries its findings. | `contract_path`, `code_commit_message`, `memory_commit_message` |
| `worktree_closeout_apply` | Judge the exact candidate trees with the knowledge gate; `knowledge-gate-refused` carries its findings. Validate every enabled explicit nonblank input, then run the whole closeout inside the call: spend the approval of the closeout, commit the code, commit the memory and record the closeout in the worktree contract. The answer is the state reached, `closed` or a refusal such as `blocked` or `closeout-gate-blocked`; nothing runs after the call returns, and there is nothing to poll. The call reads no [closeout door](../concepts.md#closeout-door), the record by which a task waits for closeout; no tool of the tool server creates one. Before a commit, the code repository's own pre-commit hook runs on the tree to be committed; the paragraph below this table describes that check. | `contract_path`, `intent_note`, explicit message for each enabled commit leg (`code_commit_message`, `memory_commit_message`), `dry_run=false`, `corrective_dispositions` |
| `worktree_integrate` | Land a closed-out task (`ff-only` or `replay`) inside the call and answer the state reached: `integrated`, `would-integrate` for a dry run, or a refusal such as `blocked-non-ff`, `blocked`, `handover-gate-blocked`, `integration-ref-race`, or `integration-ref-update-refused`. Clean final local integration clears any staged `.ar-sidecars/post-landing-debt.json` (legacy-first) and `contract.stale_entries` before publishing `completed`. After the code ref compare-and-swap succeeds, any owned code checkout is refreshed immediately before memory compare-and-swap (preserving unrelated edits/untracked files and retaining the landed code ref without reverse compare-and-swap on memory failure). On CAS failure, live protected refs are re-read to distinguish `integration-ref-race` (`failureKind: "ref-moved"`) from `integration-ref-update-refused` (`failureKind: "git-refusal"`), keeping `failureKind`, `codeRefLanded`, `codeCheckoutRefreshed`, and `gitError` inline (with `expected`, `observed`, `recovery`, and optional `codeCheckoutRefreshError` in the detail log). Nothing runs after the call returns, and the call leaves no record in the operation journal. | `contract_path`, `strategy="ff-only"`, `dry_run=false` |
| `worktree_checkpoint_landing` | Land the work gathered on the branch of an unfinished atomic master onto the branch that the master itself lands on, and keep the master open; requires the user's approval. Uses the same protected-ref compare-and-swap, immediate owned code-checkout refresh (no reverse compare-and-swap on memory failure), `integration-ref-race` vs `integration-ref-update-refused` classification, and inline `failureKind`, `codeRefLanded`, `codeCheckoutRefreshed`, and `gitError` recovery keys as `worktree_integrate`. It is not a pause: `worktree_pause` pauses a master. | `contract_path`, `strategy="ff-only"`, `dry_run=false` |
| `worktree_record_landing` | Record a commit the code landing target (and external-memory target when configured) already holds, verifying reachability against `refs/heads/`-qualified target branches and failing closed on Git errors. After disabled-mode and `contract-abandoned` checks, both non-empty commit arguments must be strict 7–64 hex commit OIDs (rejecting refs, revision syntax, hex-named ref collisions, ambiguous prefixes, and non-commit objects with `invalid-commit-oid`) and are canonicalized to full lowercase hex. Non-empty `checkpoint=false` on a series master with open non-abandoned leaves or an unreadable `task.json` (including contradictory `Completed` masters with open leaves) refuses `master-not-completed` from `not-started`, `blocked`, or `checkpointed` states (pointing to `checkpoint=true`), while empty-commit calls on `checkpointed` contracts remain idempotent `already-recorded`. On a final master recording (`checkpoint=false`), judged code never falls back to a prior checkpoint's `integrated_code_commit`, and when the validator, target reachabilities, and the landing chain's own proof pass and the only remaining findings are post-landing debt (stale entries and/or stale dependent documents), the tool stages durable `.ar-sidecars/post-landing-debt.json` beside the contract before publishing `completed` and keeps stale entry IDs on the contract; clean final recordings clear staged `post-landing-debt.json` legacy-first and clear `contract.stale_entries`, and `task_doc` `retire_master` matches that debt (or falls back to `contract.stale_entries`) only on a `completed` contract with a non-empty `integrated_code_commit`, carrying structured `postLandingDebt` unchanged into the retirement proof. Passing `checkpoint=true` applies only to series contracts (`contract-not-a-series` on leaves): it always judges the canonical incoming landed code directly, stages contained tips in `.ar-sidecars/partial-landings.json` before publishing `checkpointed`, replays idempotently (`already-recorded`) on the exact same pair, refuses non-monotonic rewinds or divergences on either leg with `checkpoint-not-monotonic` without mutating `partial-landings.json`, surfaces `staleEntries` without reading or clearing final `post-landing-debt.json`, clears `contract.stale_entries` on clean checkpoints, and permits monotonic (including same-pair) promotion to `completed` once no open non-abandoned leaves remain. A cut success answer considers `state`, `next`, `staleEntries.count`, `staleDocuments.count`, and up to 20 IDs in `staleEntries.record` in order, keeping each as it fits (naming `staleEntries.record` in `cut.omittedFields` when it fits, else counting in `droppedFields`). Refusals group findings by rule code (`ruleTotals` + `detail`), and the detail file holds complete findings and debt. Leaf recordings, validator failures, uncomputable/unverifiable debt, and chain/ownership failures hard-refuse. | `contract_path`, `landed_code_commit`, optional `landed_memory_content_commit`, `checkpoint=false`, `dry_run=false` |
| `worktree_operation_control` | Execute one currently advertised task-addressed control for an exact generation in the operation journal. Only a direct landing leaves a generation there: a closeout and `worktree_integrate` run inside their own call and record nothing, so for `operation_kind` `closeout` or `integrate` the call is refused with `lifecycle-operation-retired`, when the journal has no record of that kind or the requested generation matches a record an older build wrote. The answer names `worktree_closeout_apply` or `worktree_integrate` and leaves the journal for audit. A mismatched generation returns `lifecycle-generation-changed` with the requested and observed generation. Retry/recover preserve accepted input; cancellation proves Git safety; retire/supersede are evidence-aware. | `contract_path`, `operation_kind` (`closeout`, `integrate`, `direct-landing`), `action` (`retry`, `recover`, `resume`, `cancel`, `retire`, `supersede`), `expected_generation`, nonblank `intent_note`, action-specific inputs, `dry_run=false` |
| `direct_landing` | Grant-gated landing, from the master's branch, of a named task that holds a [direct-execution grant](../concepts.md#direct-execution), without an enclosure for that task. Verifies the code commit at the HEAD of the master's branch, or creates it from the task's uncommitted changes with `code_commit_message`; persists a durable direct-landing generation before Git mutation and recovers it through `worktree_operation_control`. | `contract_path` (the worktree contract of the master), `leaf_task_document_ref`, optional `code_commit` (verify) or `code_commit_message` (create), explicit enabled-leg messages, `intent_note`, optional gated `candidate_tree`, `leaf_id`, `dry_run=false` |
| `direct_execution_grant` | Give, take back, or reclaim direct-execution grants before work starts. Only a caller bound to the Architect role can call it. The user gives the same record with the dashboard's switch "Direct execution"; `task_doc` has no operation that gives, changes, or removes a grant. | `task_document_ref`, `action` (`give`, `revoke`, or `reclaim` — reclaim takes back only abandoned tasks' grants with clean checkouts and reports what was preserved and why; started tasks keep their grants) |
| `worktree_cleanup` | After the landing, archive/read back canonical lifecycle evidence, publish the external archive record, close seats in the task folder, and copy out reports and messages. Remove worktrees and merged task branches (using `refs/heads/`-qualified ancestry proof and checked-out-guarded, OID-bound branch deletion) before removing the whole task folder. Archive-ready is not cleanup-completed; retry this exact public call until surviving contract truth records completion. Bounded pre-locator exception: with no enclosure locator, no worktree folder, and no work branches, the call finishes with nothing to archive/delete, records the why in the surviving contract, and reads it back. This is non-terminal for task documents. | `contract_path`, `dry_run=false` |
| `worktree_abandon` | Abandon an unintegrated generation through exact contract/journal/Git authority and preserve terminal archive proof before deletion. Unconditionally refuses landed series (`integration_status` `completed` or `checkpointed` with `abandon-landed-master`) and completed leaves (`abandon-landed-leaf`), even with `force=true` or `Completed` task status, directing to `worktree_cleanup` or `lifecycle_finalize_task`. Close seats in the task folder and copy out their reports and messages before removing the whole folder. Archive-ready but incomplete abandon retries this exact public call with its archived `force` value until surviving contract truth records abandonment. Bounded pre-locator exception: with no enclosure locator, no worktree folder, and no work branches, the call finishes with nothing to archive/delete, records the why in the surviving contract, and reads it back. | `contract_path`, `dry_run=false`, `force=false` |

For a legacy series whose contract records its `enclosures/` directory as the worktree group,
`worktree_cleanup` and `worktree_abandon` preserve that directory and its child enclosures.

A closeout commits a tree only after two checks on it. First the knowledge gate and the validator
judge the candidate trees. Then the code repository's own pre-commit hook runs on the staged tree:
the hook that Git would run for a commit in that worktree. A failing hook, a change that the
hook's run made, a hook that cannot run and a hook that does not end within its bound each refuse
the closeout, and no ref moves. A pass is recorded on the commit as the trailer
`Commit-Check-Pass: tree=<tree> hook=<hook>`, where `<hook>` is the path of the hook in the
repository, and `hook=none` for a repository without a hook. A
landing reads that trailer; for a commit that carries none, the landing runs the hook itself on
the candidate tree — except for a side whose commit the landing line already stands on: a task that
changed no code lands no code commit, so that side is not checked again. Neither closeout nor
landing runs a certification of the repository;
[Repository certification profile](repository-certification-profile.md) describes the
certification.

`worktree_operation_control` serves a direct landing. The owner of a completed direct
landing that has not landed can retire it, and `recover` finishes an interrupted direct landing.
A `supersede` of a direct landing is refused as `lifecycle-direct-supersede-unavailable`; the
refusal names a new `direct_landing` call.

If the client stops waiting for a closeout, look for the `worktree_closeout_apply` row in the
[tool log](../concepts.md#tool-log) once the call has ended. The row and its detail record the
outcome.

Closeout and landing record the actual code/memory Git pair. A memory-content commit that they
create carries `Code-Commit` attribution; `memory.md` is an ignored computed cache, never an additional commit
leg or admission/recovery authority. Missing or damaged cache data does not block those operations.

Once the archive is published, retry the accepted `worktree_cleanup` or `worktree_abandon`
directly with its recorded arguments; this retry is not a `worktree_operation_control` action.
The archive fixes `cleanupArguments` even if publication was interrupted before the terminal
receipt: `{}` for `worktree_cleanup` or `{force: <bool>}` for `worktree_abandon`. Status and
conflict answers return that object and the exact `nextArgs`. An omitted argument takes its
default, never the archived value, and a different value produces a conflict.

An archive record alone does not make the enclosure locator terminal. While the locator is live,
the accepted retry reuses the published archive bytes and any existing receipt, then makes the
locator terminal. Once the locator is `terminal-archived`, `worktree_status` reads the archive
and distinguishes `archive-ready` from completion. Use the same accepted call to finish a removal
that stopped part-way; a refused terminal request names the accepted call as its retry and never
a second way to clean up.

A task that was reopened or abandoned can start again at the same worktree contract; the new
enclosure is then a successor. Its start first proves the archive of the earlier enclosure and
that the worktree contract is one that a successor may start from: a contract that
`worktree_abandon` left, or that `task_reopen` reset. When a reopened cleaned atomic series re-cut
a retired branch onto an advanced source tip, `task_reopen` writes a sanctioned re-cut tombstone
advancing the base commit(s) and appending one deterministic `reopen-recut` `sync_log` step for
re-cut legs only, and terminal archive authority verifies that tombstone deterministically by exact
recomputation and immutable archived-landing-to-new-base commit ancestry without reading live refs.
The start then replaces the contract file in one step, and only when its bytes equal that earlier
contract; bytes that already equal the successor's contract are accepted again, and any other bytes
refuse.

## Task documents

| Tool | Purpose | Main arguments |
| --- | --- | --- |
| `task_doc` | Author JSON-primary task documents and deterministic markdown. Every intrinsically valid mutation publishes during every queue/operation phase and returns per-sprint `projectionEffects`; an incomplete effect carries its exact rebuild `nextAction`. `skip_step` requires a nonblank reason; `discard-unstarted` removes only centrally proven never-started planning work without completion fiction; `Completed` refuses unresolved units. | `repo_id`, task/contract target, `operation`, the input of the edit (`fields`, `step`, `subtask`, `section`, `decision` or `review`), `dry_run=false` |
| `task_reopen` | Reopen a fully landed task under the same id so new work can be declared explicitly. A leaf that is cleaned up and stands behind the tip of its master starts again from that tip when its recorded landing is an ancestor of the tip; otherwise the call refuses. Resets `stale_entries` on the contract. On an atomic series reopen: re-cut legs on a cleaned series advance the contract base and append one deterministic `reopen-recut` `sync_log` entry (reconstructed and retained legs do not); prior-generation `post-landing-debt.json` and `partial-landings.json` sidecars are validated under CAS (refusing invalid sidecars), archived to `<task_root>/notes/reopen-sidecars/<timestamp>/`, and cleared legacy-first before writing the tombstone; branches are created via zero-old CAS `update-ref` on `refs/heads/<branch>` and rolled back on failure via checked-out-guarded, OID-bound branch deletion (preserving concurrently moved refs and reporting incomplete rollback explicitly alongside atomic sidecar restoration); uncleaned completed masters — including uncleaned standalone PR-landed masters (`integration_strategy: "pr"`, `integration_status: "completed"`, no commanding sprint) — run cleanup collection before reopening, and `dry_run=true` propagates cleanup-preview refusals while planning `would_delete` sides as retiring. | `contract_path`, `dry_run=false` |
| `lifecycle_finalize_task` | Prove the landed edge, resolve the exact contract-bound task, refuse before cleanup unless every parent/nested step is done, then complete that task and, when it declares an existing immediate parent (or names none and its folder's `task.json` master lists it), automatically derive and reconcile that exact row; a task naming none whose folder `task.json` is not a master is refused. For recorded pull-request landings (`integration_strategy: "pr"`), readiness and carryover accept either `source_branch` or the repository default branch on both code and external memory (qualified under `refs/heads/`), so closed sprint-commanded masters whose PR bypassed the sprint branch directly onto the default branch finalize cleanly and report the actual matched `targetBranch` (non-PR local merges remain strictly bound to `source_branch`). A dry run reports the row that it would complete. The parent document's own task status and higher ancestors are not completed. The call writes the status `Completed` and the time `completedAt` into the task document. Finalizing a master marks it `Completed` and never archives it: the answer says that the archive was skipped and names the `task_doc` operation `retire_master`. | `contract_path`; optional `task_doc_path`, `master_doc_path`, and `subtask_number` are independent identity assertions; `dry_run=false` |
| `closeout_queue` | Inspect or rebuild the [closeout queue](../concepts.md#closeout-queue) of one sprint, a list that may be deleted and that holds only the tasks whose closeout door waits. It is either `valid-built`, current to the task documents, or `invalid-empty`, which lists no task; a rebuild reads only the current task documents and the waiting closeout doors. No tool of the tool server creates a closeout door, so the queue holds no task. A request without `caller` is refused with `closeout-queue-caller-required`; only the sprint's Architect or Orchestrator, or the Manager of a master that the sprint commands, may call it. Each `task_doc` write rebuilds the queue of every sprint that governs the written task, and so does `rebuild`; after that, `status` answers `valid-built` with no member, and its `summary` says that the queue "contains 0 waiting door generations"; a door generation is one version of the record of a [closeout door](../concepts.md#closeout-door). `invalid-empty` is the state of a sprint for which no queue file exists yet. | `request` with `action` (`status` or `rebuild`), `sprint_task_document_ref`, declared `caller` (`role` and `task_document_ref`) |
| `curator_coherence` | Author, publish, inspect or validate the coherence record of one task, which the tool's description calls its "curator-coherence authority" (`prepare` → `publish` → `validate`). `prepare` returns `preparedBindingDigest` for the `expected_prepared_binding_digest` publish shorthand; `validate` (`state="valid"`) and live `status` (`state="current"`) return `closeoutReady: true`. | `request`: `action` (`status`, `prepare`, `publish` or `validate`) and `contract_path`, plus the fields of `publish` (either `expected_prepared_binding_digest` or the six `expected_…` headers, with explicit `judgments`) that [Tool details](../tool-details.md#curator_coherence) lists; one action's request shape at a time |

`worktree_closeout_apply` reads no closeout door and writes nothing
into the operation journal of the enclosure. The closeout's state stands in the worktree contract,
and `worktree_status` reports it; a direct landing keeps its generation in the journal.

### task_doc operations

`task_doc` authors the JSON-primary task document (`ar-task-document/v1`); `task.md` /
`<slug>.md` is generated and never parsed back. Authoring operations write task documents.
`linkage_report` leaves them unchanged; a non-dry call writes a separate report artifact,
while its dry run writes nothing. `task_doc` has no reading operation: read the rendered `.md`
file or the JSON file. Locate the doc by `task_name` (also resolves the contract for the
lifecycle key) or `contract_path`; pass `slug` for a task of a master (`<slug>.json`), omit it for
the master itself (`task.json`). `dry_run=true` builds,
validates and returns diff/wouldLose without writing. A write answers `ok` and
the changed unit in a phrase (`renderedPath` rides `create`, `reviewState` rides reviews);
the rendered Markdown and per-sprint `projectionEffects` ride the whole result in the log
file. `linkage_report`
answers the fact counts with the report location. Long `fields`/`section_body` may ride
as files (`fields_file`, `section_body_file`). A master-sync failure answers `ok:false`
with `master-sync-failed` and leaves the task document unchanged.

A successful `create` of a task, or a `set_field`/`replace` that sets or replaces the
task's `requirements`, adds `alignmentSweep` when its master has other open
tasks. Dry runs include it too. The field is advice, not a gate: it refuses
nothing and changes no document bytes. Refusals and masters with no other open
task omit it. Siblings come from the master's rows, excluding resolved rows, rows that carry
`retirement` and the edited task.

At most 12 declared siblings are listed as `openLeaves` (the other open tasks of the master),
each with `id` and `state`. A present sibling has `state: "available"` and `requirements` identities
of the form `<id>@v<n>`; `requirements: []` means present with no requirement
identities. A declared sibling whose file does not yet exist retains its `id`
with `state: "unavailable"`; that row must not contain `requirements`. An
undeclared sibling is neither read nor listed. These states are advisory and do
not block the write. Only a missing file is unavailable: malformed JSON remains
an error, not an unavailable row.

Structured packet references supply requirement identities; prose requirement
entries contribute their explicit `<id>@v<n>` mentions. With more than 12
siblings, the bounded answer instead supplies `openLeafCount` and
`masterTaskDocument`, the master's rendered Markdown path; this count form does
not replace unavailable rows at or below 12. Both forms include `message`:
"Sweep these against the new or revised packet before release
(operations/planning.md)." The path in the message names the
[planning operation](https://github.com/Foxfire1st/agents-remember/blob/main/skills/l-01-agent-lifecycles/operations/planning.md)
of the skill `l-01-agent-lifecycles`.

- `create`: new doc from `fields` (`id`, `slug`, `title`, `kind` `subTask`|`master`,
`repo`, `type`, `createdAt`, `objective`, `requirements`, `steps`,
...). A master takes `subTasks` plus ordered sections instead of steps. A sprint is created with
two empty sections: "Judgment Register", whose rows record the decisions that a `judgmentId`
names, and "Priority Register", whose rows grade a task or a master `critical`, `high`, `normal`
or `low` for the closeout queue.
- `replace`: whole-document rewrite from `fields` after schema validation.
- `set_status`: set `fields.status`. `set_field`: scalar/list
field updates (including `workerAssumptions` and `proofRequiredTargets`). `append_decision`: append `decision={at, decision, rationale}`.
- `put_open_question` takes `fields={key, text}`: append or replace the question starting
with the nonempty key within the task owner's publication; `text` starts with that key.
Alternatively, `fields={questions: [{key, text}, ...]}` validates every entry before one
publication of the whole keyed list; the single-question form is supported as well.
- Step plane (one exact existing unit, addressed by `step={id, parent?}`; `parent` selects top
level when absent or that parent's substeps): `set_step` updates exactly one unit
(`{id, title?, status?, note?, parent?}`) and never creates — an explicit status clears an
earlier skip. `add_step` creates exactly one unit, requires `{id, title}`, refuses a
duplicate id. `remove_step` deletes exactly one unit, requires nonblank `step.reason`,
records a decision entry, and may remove a done unit or operate on a Completed document.
`skip_step` takes `{id, reason, parent?}`, sets only that unit done, records intentional-skip
provenance without cascading.
- Master rows: `set_subtask` writes `subtask={number, name, file?, status?, scope?}`;
`remove_subtask` takes `{number, keep_file?}` for a terminal row and drops the row plus its
task document (`json`+`md`) unless `keep_file=true`. `disposition:'discard-unstarted'` with a
reason discards planning work that never started: forbids `keep_file`, proves absence of
canonical enclosure/operation/role-agent/review/commit evidence, removes the child sources, keeps a
typed parent audit; started or ambiguous evidence refuses with the next lifecycle route.
A row with the status `abandoned` blocks nothing: a master counts as complete when every row
is `Completed` or `abandoned`.
- `set_section` writes `section={heading, kind?, body?}`; a canonical register heading must
keep the exact register table shape (write-time validation). A new free-form section whose
heading repeats a fixed one (objective, requirements, design, non-goals, acceptance, decisions,
sub-tasks, order) is refused, and so is a new header note that restates a field (master,
dependencies, execution nature, integration branch, intent review). The refusal names the field
or the operation to use. Sections and notes that a document already holds stay.
- Review: `begin_review` takes an empty review object and opens the next review round before
the Reviewer works; the first round is round 1, and a repeat while a round is pending resumes
that round. The number of rounds is bounded by `orchestration.loops.defaults.maxRounds`, read
when the round begins, plus the extra rounds that were approved. At the bound the call is
refused `review-budget-exhausted`; a further round then needs, in the review object,
`approval={by, text}` with `by` `architect` or `developer`, and a positive `additionalRounds`.
An approval before the bound is refused `review-admission-invalid`. `reviewKind: "memory"`
selects the separate sequence of memory reviews; the default is `code`.
`record_review` takes `{verdict, findings:[{findingId, description, directives?}], producerChecksConfirmed?, assumptions?, formalReplay?}` first,
then `remainingFindingIds:[...]`; successors only shrink the sealed set. Code rounds may record
optional boolean `producerChecksConfirmed` and typed `assumptions` on the round fact; memory rounds
may record `formalReplay` attestations matching replayed `PPK-*` proof-package digests. For
`reviewKind: "memory"`, pass `candidateTree` (the 40-character hex Git tree of the
checked memory candidate) and `verdictRef` (task-relative verdict path) so closeout
can match the memory tree and record the review fact in `knowledge/history/`. Every newly
submitted blocking memory finding in `findings` or `addedFindings` must also supply a non-empty
`directives` list (`{action, target, refNumbers?, reason?}`) validated fail-closed against
the named `candidateTree` (refusal `review-directives-invalid`). A finding that a
sanctioned route adds after sealing is recorded instead as
`{verdict:"block", addedFindings:[{findingId, description, route, directives?}]}`, `route` being one of
`curator`, `advisory` and `final-check`: that round adds the finding to the sealed list and
reopens that point only, without a counted round; where the document carries a route review,
both operations require the addition's own `verdictRef`. The new blocking route record binds
that file and the previously recorded route units to the reviewed tree. The sealed finding
list stores the description, and the route history keeps the finding ID and route. The door
returns `route-review-blocked` until the Reviewer publishes a passing routed verdict for the
repair. The repair round counts toward the configured limit. Generic `record_review`
can record the finding and reopen the route, but the repair's evidence must be
published through `record_route_review` on a routed leaf. `record_route_review` takes
`{verdict, verdictRef, routes:[{route, verdict, evidenceRef}]}`. The plane stamps the
candidate tree and time, every evidence path must be a real task-relative file, and the
new record becomes the current route record. A routed addition supplies the previously
recorded routes together with the new verdict reference and `addedFindings`. Review and route-review
refusals (`review-admission-invalid`, `review-budget-exhausted`, `review-candidate-invalid`,
`review-kind-invalid`, and `route-review-invalid`) append a
`See skill://agents-remember/skills/l-01-agent-lifecycles/reference/review/rounds-and-late-findings.md#<anchor>.`
pointer to the refusal error text.
- Atomic masters: the operation targets the master's task document and binds the accumulated
candidate, membership and evidence; a child publishes no independent review; master review is
required only when the master lands into its parent. `branch_addressed=true` (accepted only for
`record_route_review` of a task that holds a direct-execution grant) binds the worktree contract
of the master and stamps the candidate tree from the branch HEAD.
- Execution graph of a sprint (the field `executionGraph`, which says which masters, or parts of
a master, wait for which): `author_execution_graph` applies one validated atomic batch of
`mutations` (`add_node`, `remove_node`, `add_edge`, `remove_edge`, `move_leaf`, `set_nature`); a
mutation that expresses a decision needs a `judgmentId`, the id of a row of the sprint's
"Judgment Register". The [execution-topology page](execution-topology.md) describes the graph
and each mutation. `attach_master` attaches one master as a single validated batch (`masterRef`, `number`, `name?`, `scope?`, `status?`, `executionNature?`, `judgmentId?`);
`detach_master` takes `{masterRef}` and refuses while any edge touches the node.
- `retire_master` archives one master with a reason. It takes
`fields={masterRef, reason, removeEdges?}` and is addressed to the sprint that commands the
master, or to the master's own `task.json` when no sprint commands it. The master's folder moves
under `0_archive/`, and the same step removes the master from its sprint. A dry run lists what
would change. A repeat of the same request finishes a cleanup that stopped part-way; a request
that differs is refused. A master is archived by this operation or, together with its sprint, by
`archive_sprint`; `lifecycle_finalize_task` never archives it.
- `archive_sprint` archives a completed sprint together with the masters it commands. It takes
`fields={reason}` and requires the sprint to be `Completed` and every row to be `Completed`,
`abandoned` or the row of a retired master, which carries `retirement`. A dry run reports
exactly what would change, and lists every master whose row is missing or differs from its
document without repairing any of them. The call retires the enclosures of each commanded
master that moves with the sprint, through the routine that abandonment uses, with that
routine's own checks, and names what it retired. A master that another live sprint also
commands stays where it is and is not touched.
A sprint whose commanded masters are not all ready answers one refusal that names each
of them with its open work. The sprint and then its masters move under `tasks/<repository>/0_archive/` of the coordination root. When a cleanup step
fails, the answer says `archived-with-hook-failures`, and a repeat of the same request runs the
remaining cleanup.
- `linkage_report` reports drift without changing task documents (`seat-doc-row` rows, which are
sprint rows without `masterRef` that name in `file` the document of the role agent that
coordinates the master, slug-only membership, where `orchestrates` names a master whose row has
no `masterRef`, mismatches, and uncommanded masters, which the sprint's decisions name and the
sprint does not command); non-dry calls write a separate report artifact.
It also lists, as `stray-task-file`, every file that is named like a task document or a contract
and lies outside the product's own places in a task folder, for example under `notes/`. No lookup
reads such a copy. A contract at one of the product's own places whose recorded path names another
file is refused with both paths.
- `Completed` refuses while any declared step/substep or master row stays unresolved.

`create`, `replace` and `set_field` also write these fields:

- `waitsFor`: the tasks of the same master that must land before this task. `task_doc` refuses an
  id that the master does not list, an abandoned task, the task itself, a task of another master
  and a cycle, each with the offending id.
- `nonGoals` and `acceptance`: two Markdown texts of a master or a task. The rendered Markdown
  shows "Non-goals" after the objective and "Acceptance" after the design.
- `intentReview`: the intent review of a task, with the state `pending`, `review-first` or `go`.
  A new task starts with `pending`. Every start of the task, by `worktree_start` or by a role
  start, is refused `intent-review-open` until `go` is recorded through `set_field` with
  `fields.intentReview`. A master carries no intent review.
- `knowledgeMaintenanceScope`: with `true`, the
  [worklist](../concepts.md#worklist-and-knowledge-gate) of the task, the list of knowledge that
  the Curator must answer, classifies every knowledge entry of the memory base, not only the
  entries that the task's change reaches.
- `expectedKnowledgeEffects`: the invariant and family effects that the task expects. The
  worklist then marks each reached item as planned or unplanned and raises every declared effect
  that no [judgment row](../concepts.md#judgment-row) of the Curator delivers.
- `completedAt`: the time of completion. `lifecycle_finalize_task` writes it.

## Role agents

A role agent is a chat of a harness that the host (Paseo) runs in one role for one assignment.
Some codes and labels of the product say "seat" for a role agent or for its place in a task.
[Roles and role agents](../roles.md) describes the roles and how they work together. This
section describes the tools.

| Tool | Purpose | Main arguments |
| --- | --- | --- |
| `role_start` | Start one role agent for one selection of task documents. A role agent that calls it becomes the parent of the role agent it starts. Repeating `request_id` reconciles the same role agent and never starts a second. | `role`, `request_id`, the document references that the role requires (`sprint_document_ref`, `master_document_ref`, `task_document_ref`), optional `agent`, `model`, `effort`, `feature_values`, `step_up`, `replaces_agent_id`, `replaces_interrupt_turn=false` |
| `role_start_set` | Start the role agents of one task in one call: the Worker, the Reviewer and the Curator, or, for a [consolidation task](../roles.md#a-consolidation-task), the Consolidator and the Reviewer (no Worker and no Curator; the task document's `consolidationList` decides). Only the Manager of the task's master can call it. The Worker or the Consolidator opens; the Reviewer (and, on an ordinary task, the Curator) is held, unless `reviewer_message` opens the Reviewer. Repeating `request_id` reconciles the same role agents and opens no held role agent. The tool does not prescribe the order in which the instructions of the roles start the stages. | `request_id`, the three document references, optional `reviewer_message`, the choices for each role in `worker` / `consolidator` / `reviewer` / `curator`, `replaces`, `replaces_interrupt_turn=false` |
| `user_settings_init` | Preview or create the user settings file with one harness for all roles or a harness for each named role. An existing file is read and never overwritten. The target `host-authority` is refused, because the preparation of the host writes the `paseoRuntime` block. | `target` (required; use `"role-settings"`), optional `harness` or `roles`, `dry_run=false` |
| `role_message` | Send one text message to one role agent; with `wait`, return its reply. | `text`, `agent_id` (alone or with matching `role`/document references) or `role` with its required document references, optional `body`, `attach`, `wait=false`, `timeout_seconds=300`, `withdraw_held_message_id` |
| `retire_child` | Archive a role agent by ID within the caller's scope and record the retirement. | `agent_id`, `role`, optional `sprint_document_ref`, `master_document_ref`, `task_document_ref`, `reason`, `interrupt_turn=false` |

[Tool details](../tool-details.md) explains `role_start_set` and `retire_child` at length. The
section "user_settings_init" of the [settings reference](settings-json.md) describes the file
that `user_settings_init` creates.

### Who can start which role

A role agent starts only the roles that its own role allows:

- An Architect starts an Investigator, an Orchestrator, a Manager, a Worker, a Consolidator, a
  Reviewer or a Curator.
- An Orchestrator starts a Manager, a Worker, a Consolidator, a Reviewer, a Curator or an
  Investigator, each under its own sprint.
- A Manager starts a Worker, a Consolidator, a Reviewer, a Curator or an Investigator, each under its
  own master.

A start of another role is refused `role-may-not-start-role`. A selection outside the caller's
own sprint or master is refused `selection-outside-callers-scope`.

The role launcher of the dashboard starts every role with that role's selection. The role agent it
starts has no parent, and such a start cannot replace a role agent. A chat outside Agents Remember
holds no role and is not a way to start one; every seat starts from the dashboard or from a role
agent that may start it. A tool server with no role binding is refused `caller-has-no-binding` and
pointed to the dashboard. The product registers no tool server in a harness.

Each role takes one selection of task documents. An Architect and a Bootstrap name no document.
An Orchestrator names a sprint. A Manager names a master, and its sprint when a sprint commands
that master. A Worker, a Consolidator, a Reviewer and a Curator name a master and a task, and the
master's sprint when a sprint commands it. An Investigator names no document, a sprint, a master, or a sprint and a
master, and never a task. A master that no sprint commands is named alone; a sprint named for such
a master is refused, and the refusal says that the master stands on its own. One selection carries
at most eight Investigators that are not closed; a further start is refused
`investigator-capacity`.

Starts run one at a time. A call waits up to 60 seconds for another start to end; then it is
refused, and its `nextAction` says to call again with the same arguments. Only the role agent that
started an execution repeats its `request_id`. A request that has a stored answer is answered
from it. An explicitly retired role agent is never started again; a non-step-up `rejected`
launch, a closing leaf receipt, or a receipt without a saved replay request is reconciled and
never started again. A `stopped` launch (including one observed as archived on the host) or a
`rejected` step-up launch that still holds a saved replay request and is neither explicitly
retired nor closing can restart on a repeat of its `request_id`.

`step_up` takes one sentence of reason. The start then uses the alternative launch choices that
`orchestration.roles.<role>.stepUp` names in the user settings file; the
[settings reference](settings-json.md) describes that entry.

### What a start on a task prepares

A start of a Worker, a Consolidator, a Reviewer or a Curator prepares the task's enclosure itself: the code
worktree, the memory worktree and the task's workspace in the host. No other call has to come
first. The whole result says in `preparation` whether the enclosure and the workspace were
created or found. When the start cannot prepare them, it is refused with the reason and the next
step.

The start is refused `intent-review-open` while the task's intent review is not `go`.

When the task's workspace in the host is archived, the start opens a new workspace for the task
and starts the role agent there. The archived workspace stays archived, and a repeated start
finds the same new workspace. When more than eight workspaces of the task in a row are archived,
the start is refused and names the task and the count.

The start writes the copies of the task document and of its requirement files into the folder
`task-documents/` of the enclosure and nothing else; the file `INDEX.json` there has one row for
each copy. A missing requirement file does not stop the start: its row in `INDEX.json`, the
[handover](../concepts.md#handover) and the answer name it.

### One role agent for each role of a task

A task holds one role agent for each role. A start with a new `request_id` for an occupied role
names the holder. For an ordinary leaf replacement, name the holder with `replaces_agent_id`
within `retire_child` scope; a holder in a turn or with running subagents requires
`replaces_interrupt_turn=true`. For a step-up leaf replacement (explicit `step_up` or automatic
step-up), only the holder's starter may replace it, and the start is refused with HTTP 409 if
the holder is in a turn, waiting on a permission prompt, or has running provider subagents, even
when `replaces_interrupt_turn=true`. The successor's handover names the former holder's report
paths. In `role_start_set`, `replaces` names each holder. Starting a Manager or Orchestrator
requires its earlier execution to be closed. The start records eligible retirements, and child
seats continue.

### The answer of a start

A start that carried through answers `ok`, the id of the role agent in `agentId`, and the places
of the handover in `handoverArtifactPath` and `handoverFilePath`. It adds a `warning` when the
caller must know something, for example a missing requirement file. A start of a Bootstrap adds
the addresses of the dashboard and of the chat (`dashboardAddress`, `chatAddress`, each with a
detail field) and a `nextAction`.

A start of a Reviewer or a Curator that answers running adds `productMessage`: what became of the
product's start message to that role agent (see [Brief](../concepts.md#brief)). Its
`moment` is `review-start` or `curator-start`. Its `state` is `delivered`, `held` (waiting for the
recipient's turn; `heldMessageId` names the message), `refused`, or `not-sent` when the message
could not be made; `problem` says why for the last two. When the product creates a moment file, `file` names that brief with every touched rule in words.
For unconverted memory, the delivered notice has no `file`. `messageFile` names the filed
message when supplied. A held Reviewer or Curator
gets the message when it opens, as part of its first turn, and its start answer has no
`productMessage`. A repeated start sends nothing again. A failed message never fails the start.

In a short start answer, the warning puts missing requirement filenames before other notices
so the names fit first. `warningCut` marks shortened warning text.

Every other outcome answers with its `status`, its `detail` and a `nextAction`. The status `held`
means that the role agent takes its first turn with the first message addressed to it. The status
`rejected` means that the launch is closed and `agentId` names no usable role agent. After the
status `unknown`, the same call with the same `request_id` reconciles the same role agent.

The whole result, in the file that `log` names, also holds `preparation`, `parentAgentId`,
`reportPath`, the `choices` of the launch, `taskDocumentFiles` and `secondCopyLoaded`.

A role agent that the host runs receives the tools of its role once, from the tool server
`agents-remember-task` that the start gives it. `secondCopyLoaded` says whether the role agent's
harness may also load a second copy of the tools, and the start's answer and the dashboard carry a
`warning` that names the old registration and says to remove it. The finding follows the start's
receipt: a Claude launch records the rule the host applies, and a launch over ACP records that the
session is given the request's servers alone, so neither warns. A launch with no such record warns,
because the harness may load its own registration beside the task server. The start changes no
configuration file of the user or of the harness for this.

The harness of the role agent starts `agents-remember-task` as a
[forwarder](../concepts.md#forwarder) for each of its threads, and every forwarder joins the
role agent's one [seat server](../concepts.md#seat-server). When that seat server is lost, the
forwarder starts or joins another and opens the tool session again by itself, and the next call
is answered. A call that the loss met gets an MCP error in place of a tool answer:

| Code | What it says | What the caller does |
| --- | --- | --- |
| `-32001` | the seat server was lost while the call ran; the outcome of the call is not known, and it may have run | check the result before calling again |
| `-32002` | no seat server could be reached or started; the call was not sent | call again |
| `-32003` | the seat server runs a build that this thread's forwarder cannot talk to; the call was not sent | reload the role agent |

After a seat server of another build took the thread over, the forwarder also tells the harness
that the list of tools may have changed.

For eager harnesses that start `agents-remember-task` at seat creation (and on legacy `open-held`
re-confirmation), the start confirms one live attached bound server for the seat's
`(agentId, requestId)` before sending the opening message and records the outcome in
`bindingConfirmation` on the start receipt and held-seat opening answer. Direct-harness servers are
confirmed under the seat's harness process tree (`ancestryChecked: true`) with zero foreign or
unreadable bindings. When a seat-neutral external daemon spawns the forwarder outside the harness
subtree, confirmation requires exactly one live attached matching server and a PID-reuse-safe
ancestor check showing zero foreign-seat `PASEO_AGENT_ID`, recording `ancestryChecked: false` and
`ancestrySkippedReason: "external-mcp-spawner"`. On seat creation (never legacy `open-held`), when
a discovery-then-disconnect external spawner exits its short-lived forwarder before confirmation
finishes, confirmation settles on an exact-1 live detached seat server outside the harness subtree
after a 1.0-second settle window (applying the same foreign-ancestor check) and records
`ancestryChecked: false` with `ancestrySkippedReason: "external-mcp-spawner-detached-seat"`. Across
both external-spawner paths, a same-UID ancestor (such as `systemd --user` holding
`CAP_WAKE_ALARM`) whose `/proc/<pid>/environ` returns `EACCES` while `/proc/<pid>/status` shows
permitted capabilities the reader lacks (`(CapPrm & ~CapEff) != 0`, with `processStart` re-checked
after reading `status`) is skipped and disclosed in `bindingConfirmation.skippedAncestors` as
`[{"pid": <pid>, "reason": "capability-protected"}]` (omitted when empty); every other unreadable
same-UID ancestor still fails closed with `unreadable-binding`. On
hosts without `/proc`, confirmation verifies `(agentId, requestId)` without ancestry and records
`ancestrySkippedReason: "proc-unavailable"`.

### Messages

`role_message` sends one text to one role agent. Only a role agent that AR launched can call it
(AR is short for Agents Remember): a chat without a role is refused `caller-has-no-binding`.

The call names its recipient by `agent_id`, by `role` with the document references that the
role's selection requires, or by `agent_id` together with matching `role` and/or document
references (for a Manager, `task_document_ref` pointing to its `master_document_ref` is
accepted when `master_document_ref` is omitted or agrees). Any contradiction between `agent_id`
and supplied `role` or document references, or supplying neither `agent_id` nor `role`, is
refused `recipient-not-found` fail-closed without delivery; an address by role never means the
caller itself. Addressing the caller's own `agent_id` is also refused. The recipient reads
the text behind one line that names the sender:
`From <role> · <task id or Projects> · agent <sender agent id>`.

`text` holds at most the number of characters that `orchestration.roleMessageLimit` sets, which
is 1,000 unless the settings name another number. A longer text is refused `message-too-long`.
`body` takes the full text of any length, and `attach` takes the paths of files. Both go into the
message file, and the delivered text names that file.

Without `wait` the call answers `ok`, the status, and how the recipient took the message in
`taken`, once the host accepted the message. With `wait` it returns when the turn that consumed
the message ends. When the host cannot say which turn consumed the message, the call returns
`accepted` without a text and detail says the reply must be read later. A reply to a message
delivered during a turn can be the running turn's text; detail says so then. A reply over the
bound of the answer arrives as its beginning, and the whole reply is in the detail file that
`log` names. A finished turn is a fact about the recipient's turn; it does not say that the
recipient accepted a requirement. Advice: never wait on a role agent that may be waiting on you.

A recipient that is in a turn takes the message into its running turn only where the host can
steer the recipient's harness; the answer then says `taken: "steered"`. For every other harness
the message is held with the reason `recipient-in-turn`, and the turn goes on. Where the host
replaced the running turn all the same, the answer says `taken: "replaced"` and carries a
`warning`. In a short message answer, `warningCut` marks shortened warning text.

### Holds and refusals

A recipient waiting on a permission decision, whose start has not finished, or that is in a turn
the host cannot write into is answered `held`, not refused: the answer carries `status` `held`,
the reason (`heldReason`), what waits and why (`detail`), the permission as the host names it or
null when unnamed (`permission`), the sender's waiting counts (`waitingMine`, `waitingTotal`),
and the issued id (`heldMessageId`). A held message is delivered, in the order taken, when the
recipient can be written to; the sender does not send it again. A later call withdraws a held
message with `withdraw_held_message_id`, and its answer reports the withdrawal in
`withdrawnHeldMessageId`.

`heldReason` has one of these values:

- `permission-pending`: the recipient waits for a permission decision.
- `start-unfinished`: the recipient's start has not finished.
- `recipient-in-turn`: the recipient is in a turn that the host cannot write into.
- `held-seat-unopened`: the role agent is held and takes its first turn with its first message.
- `held-behind-waiting`: earlier messages still wait for the recipient.
- `host-unreachable`: the host did not answer. The message is held, not lost, and is delivered at
  most once when the host answers.
- `provider-limit`: the usage limit of the recipient's
  [model provider](../concepts.md#model-provider) holds it. The answer carries `limitedUntil`
  with the recorded reset time. While a limit is active, the dashboard rechecks the usage report
  every five minutes. If the host reports an early reset, or a falsely reported exhausted window
  `(reportId, windowId, resetsAt)` is suppressed until its `resetsAt` — either automatically when
  a mapped bound seat executes an AR MCP tool call during a live turn (`host-activity.json`
  `in-turn` or `permission` with `eventAt > recordedAt`) or via `agents-remember provider-limits
  suppress` (reversible with `unsuppress`) — and no other unsuppressed exhausted window remains
  for the seat's reports, the next eligible drain sends the held messages in order. Any other
  exhausted account-wide window continues to hold the seat until its own reset. When the end of
  the limit is known, the dashboard schedules those holds at reset independently of its ordinary
  receipt sweep. When the recipient is ready at reset, the queued messages are due in the order
  taken: within about 30 seconds while up to about 300 recipients wait, and for a larger backlog
  at the host's measured rate of about 11 recipients a second. The reset scheduler delivers with
  16 workers. The dashboard's queue of receipts that hold messages keeps up to 512 recent receipts
  for 24 hours; an older receipt is not named by the queue, and the store remains the authority,
  so a later walk can still reach it.

Code `recipient-busy` is refused outright only when the recipient already holds twenty messages;
that refusal names two ways on: wait for a delivery, or withdraw a waiting message. Every other
refusal names one reason: `recipient-not-found`, `recipient-archived`, `recipient-ambiguous`,
`recipient-cannot-be-resumed`, `scope-check-failed`, `caller-has-no-binding`,
`no-paseo-runtime-configured`, `message-too-long`, `message-file-failed`, `settings-invalid`, or
`host-unreachable` when the host does not answer and the recipient cannot be found. The refusals
`recipient-busy`, `message-too-long`, `message-file-failed`, and `recipient-archived` append a
`See skill://agents-remember/skills/l-01-agent-lifecycles/reference/message-handover.md#<anchor>.`
pointer to `nextAction` (ordinary `held` answers carry no refusal pointer).

The full procedure of a sender for held answers and for a full store is
[Message handover](https://github.com/Foxfire1st/agents-remember/blob/main/skills/l-01-agent-lifecycles/reference/message-handover.md).

### The line a parent receives when a turn ends

When a turn of a role agent ends, the host's plug-in gives the role agent that started it one line
only when the end concerns that parent: a turn that did not complete, a last line that starts
`IDENTITY MISMATCH:`, a turn without a [hand-off](../concepts.md#hand-off) by a role agent that
the plug-in never sends back to its work, the third or a later such end in a row by a Worker, a
Consolidator, a Reviewer or a Curator, a declared wait that the plug-in stops checking, a declared
wait on an agent that the role agent has sent nothing, or an end for which the plug-in cannot read
the host's state and the turn holds no hand-off. A hand-off to anyone, a reply to a sender that
waits for it, and every other end give the parent no line, and a turn that delivered a
`role_message` to the parent gives none either. The plug-in keeps a row for every turn end in its
own log, `turn-ends.jsonl`, and the row of an end that gave no line says `"parentLine": "none"`.
The line reads:

```text
turn ended: <role> <agent id> · <task>; last line: <text>; newest report: <path>
```

The text after `last line` is the role agent's last line, cut at 300 characters. A parent that is
in a turn receives the line when it is free. When the parent of a Worker, a Reviewer or a Curator
is archived, the line goes to the current Manager of the task's master. When a Worker, a Reviewer
or a Curator ends a turn with no [hand-off](../concepts.md#hand-off), the plug-in first sends a
message to that role agent itself, at most two times in a row; from the third such end on, the
parent receives the line, marked with the count — except when the turn's last line starts
`IDENTITY MISMATCH:`, which skips the 60-second wait and wake messages and goes immediately to
the parent unmarked.
[Roles and role agents](../roles.md) describes a turn that ends without a hand-off.

### Message files and the tool log

Messages are filed at the narrowest task document that sender and recipient share. Messages
between role agents of one task use that task's `notes/messages/<task-slug>/`; messages whose
narrowest shared task document is the master or the sprint use its `notes/messages/`. With no
shared task document, the message is filed in the folder of the sender's role beside the launch
records of the role agents of that role that work on no task document:
`<coordination-root>/notes/reports/paseo-native-executions/<sender-role>/messages/`.
An enclosure's `messages` link is a view of its message folder, not a separate place of filing.
The whole result of the call, in the file that the answer names in `log`, holds `messageFile` and
`messageFileSha256`. The two identify the bytes that were filed, including the `.undelivered.md`
file of a refused delivery and a wait reply longer than the message limit. A filed message and
the log line of a call show what was attempted and returned; they do not show that the recipient
accepted the content.

Before claiming no send, search the complete message folder for the narrowest shared task and
the tool log with its detail files. The calls of an active enclosure are logged under its `logs/`;
otherwise use the [transcript root](../concepts.md#tool-log), the folder that the key
`transcriptRoot` of the settings file names, whose default is `<coordination-root>/logs/mcp`.
Terminal lifecycle calls use that configured transcript root. See
[Tool log](settings-json.md#tool-log) for which call is logged where and how long a log is kept.
A missing file in one assumed default folder is not evidence that no message was sent.

## Review page

| Tool | Purpose | Main arguments |
| --- | --- | --- |
| `explainer_control` | Update or retire one task's explainer, or claim a master as its architect. `retire` archives the explainer's chat in the host and removes its workspace completely, for an explainer in any state (live, closed, archived, missing): the Git worktrees are removed and pruned and the folder of the workspace is deleted. The task's published revisions, grades and retire records stay. `claim` is open to any Architect that the host runs; it writes the record that binds the master to that Architect and nothing else. `update` and `retire` are accepted only from the Architect that the record names; any other caller is refused `not-this-masters-architect` and claims first. A refused action is a typed answer, never an error of the tool server. | `action` (`update`, `retire`, `claim`), `repo_id`, `task_name` (the folder name of the master), `leaf_id` (the id of the task) for the two task actions, `receipt_id` for a `retire` |

The start of an explainer adds four tools to the explainer's tool server
`agents-remember-task`. Only an explainer has them; no other role is offered them. The
start supplies the explainer's workspace and the task folder; a grade call carries the
explainer's current binding and the fingerprints of the blocks. No caller selects a workspace. The explainer reports
to the Architect with `role_message`.

| Tool of the explainer | Purpose | Main arguments |
| --- | --- | --- |
| `render` | Check the draft in Chromium and publish the next task revision. Write admitted claims to `drafts/assets/claim-map.json` first. Answers publication state, revision and run-file locations; open images from those files. | none; uses the workspace that the start supplied |
| `define_category` | Define a review-block category with 2–5 grades, highest first; a conflicting existing scale/meaning refuses. | `name`, `scale`, `binding`, optional `meaning` |
| `remove_category` | Remove a category and its grades in the workspace. | `name`, `binding` |
| `grade` | Grade named review blocks with a reason; stale binding refuses and long refusal lists move to a named file. | `references`, `category`, `grade`, `reason`, `binding` |

The review page has no control that runs an update. The Architect that claimed the task's master
runs it with `explainer_control` and the action `update`. The update binds the explainer's
workspace again; it starts no role agent and sends no message.

The page's button "Retire chat" does not pass through this tool: it calls a route of the
dashboard. The `task_doc` operations `retire_master` and `archive_sprint` retire the explainer
of every task they archive, with its workspace. The explainer's workspace of a task is built by
the first request that the user sends from the page, never by opening the page, and none of
these calls starts a model turn. [Review page and explainer](../guides/review-page-and-explainer.md) describes the page.
