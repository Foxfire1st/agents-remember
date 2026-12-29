# Formal verification proving workflows

The Architect, Worker, Curator, and Reviewer read this file before declaring proof obligations or authoring, checking, replaying, or reading formal proof records. It covers both proving during active development and starting a proof later from saved memory without code changes.

## Concepts and records

- **Architect proof obligations (`proofRequiredTargets`):** During planning, the Architect declares consequential `INV-…` or `FAM-…` guarantees requiring formal Bend2 proofs in `proofRequiredTargets` on the leaf `task_doc` (normative for both active development under Workflow A and unchanged-code proof leaves from saved memory under Workflow B). Waiving a declared or active proof gate requires an explicit Developer-authorized scoped `FormalException` recorded on the leaf task document.
- **Assumption (`ASM-…`):** Durable record under `knowledge/assumptions/ASM-<id>-<slug>.json` capturing a reliance premise, its basis, append-only attributions, and digest-bound assessments. A revised assertion produces a new digest and never inherits an earlier acceptance.
- **Opaque formal sources:** Raw Bend2 proof files under `knowledge/formal-sources/<package>/<file>.bend` in the paired memory worktree. These files are opaque bytes outside the JSON formatter, citation parser, and derived-index record parser.
- **Proof package (`PPK-…`):** Durable record under `knowledge/proof-packages/PPK-<id>-<slug>.json` declaring the engine (`bend2`), pinned toolchain resolution identifier, entrypoint, exact `sourceFiles` SHA-256 digests under `knowledge/formal-sources/`, and the latest check result (`latestRun`).
- **Formal claim (`FCL-…`):** Durable record under `knowledge/formal-claims/FCL-<id>-<slug>.json` binding one checked declaration (`declarationName` and `declarationDigest`) in a `PPK-…` package to one invariant (`INV-…`) or family (`FAM-…`) target, with `covers` (`targetId`, `targetRevision`, `clauseSummary`, `uncoveredClauses`), `assumptions` (`ASM-…`), `codeScope`, optional acyclic `dependsOnClaims`, and optional Developer-authorized `exception`.
- **Evidence statuses:** `knowledge_read` and the Intent Reviewer report the same server-computed guarantee formal evidence status: `verified`, `stale`, `failed`, `unverified`, `exception`, or `incomplete`. Formal evidence is strictly separate from test checks (`PRF-…`), and an `exception` never reports as `verified`.

## Workflow A — Proving during development

Use this workflow when a leaf changes code and records reliance assumptions or formal proofs for a consequential guarantee.

1. **Worker records assumptions:** Before handing off a freeze, the Worker records `workerAssumptions` on the leaf `task_doc` (`operation="set_field"`, `fields={"workerAssumptions": {"entries": [...]}}`). Each entry names a unique `key`, `proposition`, `basis`, and optional `targets` and durable `ref`. Use `{"entries": []}` to declare that no assumptions apply; omitting the field leaves the account absent. Never place host-absolute, scratch, or secret paths in `ref`.
2. **Reviewer challenges or accepts in code review:** In the code review lane (`task_doc` `operation="record_review"`, `reviewKind="code"`), the Reviewer records `assumptions` entries naming `assessedKey`, `assessedDigest`, `stance` (`accepted`, `disputed`, `superseded`, or `withdrawn`), and `reason`. If the Worker revises a disputed assumption, the Reviewer assesses the new digest on the next round. Code review rounds forbid `formalReplay`, and memory review rounds forbid `assumptions`.
3. **Curator authors proof sources and records:** After code review passes, the Curator materializes producer assumptions into `ASM-…` records, writes `.bend` proof sources under `knowledge/formal-sources/`, and runs the isolated command-line interface (CLI) checker with a false negative-control proof that must fail:
   ```text
   agents-remember verification check <package-or-ppk-path> --negative-control <false-control-path> --json
   ```
   The Curator writes the resulting `PPK-…` (`kind: "proof_package"`) and `FCL-…` (`kind: "formal_claim"`) records through `knowledge_write` (or the admitted serving-build CLI) with exact `sourceFiles` hashes, `latestRun` evidence, and matching `declarationDigest`.
4. **Pre-review quality check vs closeout gate:** Running `memory_quality_check` before memory review verifies valid bindings, fresh premises, and passing `latestRun`, and reports missing Reviewer replay as non-blocking `pending_reviewer_replay`. Closeout and landing enforce strict verification and block until independent Reviewer replay matches the candidate memory tree.
5. **Reviewer replays read-only and judges correspondence:** On the frozen candidate memory tree, the Reviewer runs `agents-remember verification check` read-only with `--negative-control` (making zero edits to memory or code), inspects semantic correspondence between the code, the target guarantee, and the Bend2 model (verifying that `covers.clauseSummary` and `covers.uncoveredClauses` are honest and that all relied-on assumptions are named), and records memory `task_doc` `operation="record_review"` (`reviewKind="memory"`) with `formalReplay`:
   - `confirmed: true`
   - `runs`: one entry per required package carrying `packageId`, `packageRevision`, `sourceClosureSha256`, `emittedBendttSha256`, `resolutionId`, `outcome: "passed"`, `negativeControlPassed: true`, `correspondenceReviewed: true`, and optional durable `evidenceRef`.
6. **Blocking repairs and exceptions:** To block a formal record in memory review, attach structured repair directives (`action: "update_record"` targeting the `PPK-…`, `FCL-…`, or `ASM-…` identifier). Closeout and landing block on stale, failed, missing, or un-replayed relied-on proofs (`proofRequiredTargets` or active `FCL-…`) unless the Developer explicitly authorizes a scoped `FormalException` recorded on the leaf task document and bound to exact target revision, code-scope blobs, and assumption revisions. Any drift automatically reverts an exception to `stale`.

## Workflow B — Later proof from saved memory (unchanged code)

Use this workflow to prove a saved guarantee after the original development task workspace has been disposed, when the proof leaf changes no code.

1. **Keep the code worktree clean:** Do not make a fake code edit and do not forge a code-PASS review round. Unchanged-code leaves use the hosted no-code route exemption (`not-required-no-code-change`) cleanly.
2. **Read saved guarantees and assumptions:** Call `knowledge_read` (`view="record"`, `view="records"`, `view="impact"`, or `view="search"` with `kinds` including `invariant`, `family`, and `assumption`) to inspect the saved `INV-…`, `FAM-…`, and `ASM-…` records and their code anchors.
3. **Author and check the proof:** The Curator writes opaque `.bend` files under `knowledge/formal-sources/`, executes `agents-remember verification check` with `--negative-control`, and commits `PPK-…` and `FCL-…` records through `knowledge_write` (never editing code).
4. **Independent Reviewer replay:** The Reviewer replays `agents-remember verification check` read-only on the frozen candidate tree, checks semantic correspondence against the code and saved guarantee, and records memory `task_doc` `operation="record_review"` (`reviewKind="memory"`) with `formalReplay`.
5. **Log formalization discoveries through ordinary records:** When proving uncovers a missing assumption, specification ambiguity, or code defect, do not silently weaken the claim or hide the gap. Record the discovery through ordinary `knowledge_write` records (`weakness` `WKN-…`, `incident` `INC-…`, `assumption` `ASM-…`, or `decision` `DEC-…`) and report the finding to the owning seat or Manager via `role_message`.

## Premise changes and guided-pipeline boundary

- **Premise reopening:** Changing code in `codeScope`, revising the covered guarantee, revising or disputing a relied-on `ASM-…`, editing formal sources, changing an upstream claim in `dependsOnClaims`, or updating the toolchain reopens the `FCL-…` claim as `stale` even while the `.bend` file still type-checks.
- **Guided-pipeline preflight refusal:** Local guided curation (`agents-remember curate`) fails closed read-only before mutating memory and routes to a full-capability Curator seat whenever a leaf declares `proofRequiredTargets`, touches or carries stale active `FCL-…` or `PPK-…` records, or receives a memory blocking repair directive targeting `PPK-…` or `FCL-…`.
