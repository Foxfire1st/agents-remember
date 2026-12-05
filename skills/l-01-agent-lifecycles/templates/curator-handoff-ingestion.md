# Curator handoff-list ingestion

Curators and Consolidators use this reference to author handoff-list fields, prepare writer input, admit records and record decisions. The [producer contract](curator-handoff-list.md#the-entry) owns the thirteen entry fields and the producer/Curator boundary.

## Quick-reference handoff skeleton

Call `knowledge_write` directly with `commit: true` when your handoff is ready: `commit: true` validates shape, worklist agreement and the full resulting tree atomically before writing and writes no memory file on refusal. Reserve `commit: false` for exploratory checks. New `records[]` items omit `id` and add `slug`; existing dependents accept `stands_on_patch`, existing invariants/families accept `"keep": [...]`. Updating any existing base `DEC-*`/facet record in `records[]` requires a matching `history[]` row (`changed`/`retired`) in the same handoff. When `proofs[]` lists exact `<path>::<Class>::<method>` (or `<path>::<test>`), omit bare test-file prose in `evidence`. After `knowledge_write` (`commit: true`), run `memory_quality_check` (skip redundant standalone `knowledge_integrity_check`). When `memory_quality_check` returns `qualityChecklistStatus="ready-for-closeout"` and `checklistStatus="coherence-required"`, run `curator_coherence` `prepare` -> `publish` -> `validate`. Once `validate` returns `state="valid"` and `closeoutReady: true`, stop without re-running `memory_quality_check` unless code or memory changed (or you recorded coherence assessments to render into `<enclosure>/reports/curator-memory-quality.md`).

```json
{
  "entries": [
    {
      "id": "E-1",
      "kind": "clause",
      "statement": "Every admitted write validates its resulting memory tree before writing files.",
      "target": [
        {
          "path": "src/writer.py",
          "locator": {"kind": "symbol", "value": "write_knowledge"},
          "rationale": "Validates the candidate memory tree before publishing files.",
          "role": "enforcement"
        }
      ],
      "found_at": [{"path": "src/writer.py", "locator": {"kind": "line_range", "start": 10, "end": 20}, "commit": null}],
      "disposition": "satisfied",
      "disposition_source": null,
      "evidence": "pytest tests/test_writer.py::WriterTests::test_validates_before_write",
      "authority": {"task_document": "tasks/app/demo/01_leaf.json"},
      "resolution": null, "validated_at": null, "record_action": null, "supersedes": null,
      "title": "Writer validates resulting tree before file publication",
      "scope": {
        "applicability": "Every converted-memory write through the shared writer.",
        "conditions": ["The candidate tree is validated before any file write."],
        "exclusions": ["Preview runs write no files."]
      },
      "admission": {"criteria": ["guarded_by_test"], "justification": "Test proves invalid trees write no files."},
      "proofs": [{"test": "tests/test_writer.py::WriterTests::test_validates_before_write", "facet": "Refused candidate writes zero memory files."}]
    }
  ],
  "records": [
    {
      "key": "dep-1", "kind": "dependent", "id": "DPD-...",
      "fields": {
        "document": "docs/guide.md",
        "stands_on_patch": {"keep_unchanged": true, "add": [{"kind": "record", "id": "handoff:E-1"}], "remove": [{"kind": "file", "path": "src/old.py"}]},
        "confirmed": {"task": "DEMO-L1", "role": "curator", "statement": "Guide matches current writer validation flow."}
      }
    },
    {
      "key": "inv-upd", "kind": "invariant", "id": "INV-...",
      "keep": ["title", "applicability", "conditions", "exclusions", "admission"],
      "fields": {"statement": "Every admitted write validates its resulting memory tree atomically."}
    }
  ],
  "history": [
    {"subject": "INV-...", "disposition": "changed", "effect": "clarify", "reason": "Updated wording after refactor.", "covers": [{"id": "RLZ-..."}], "because": ["DEC-..."]},
    {"subject": "onboarding:src/writer.py", "disposition": "updated", "reason": "Updated card for new validation order."}
  ]
}
```

## Curator-authored semantic scope

Before an entry becomes a durable invariant, the curator adds `scope` alongside the producer's
unchanged fields. It carries the invariant revision's semantic fields:

```json
"scope": {
  "applicability": "Retry attempts admitted by the shared deadline budget.",
  "conditions": ["The caller supplies its remaining deadline."],
  "exclusions": ["Interactive retries outside this budget."]
}
```

All three keys are required; `[]` means the curator examined that field and found no clauses.
Missing or malformed scope is `unfilled_curation_scope`, refused per entry before writes, including in a dry run. The producer never guesses these fields. Applicability describes
where the obligation holds; conditions and exclusions describe its real boundaries. Ingest workflow,
disposition and evidence provenance are not substitutes for semantic scope.

The writer stores these fields as `applicability`, `conditions` and `exclusions`. Rerunning the same list updates the record this leaf created from that entry; updating a stored invariant names it in `invariant_id` (and records authored by another leaf also need a `history` row; see [the writer's input sections](#the-writers-input-sections)).

## The curator's authored keys beside the thirteen fields

The thirteen fields in [the producer contract](curator-handoff-list.md#the-entry) never change. The curator adds its own keys to an entry (a producer emits none):

- `scope` (required for a new invariant; see [Curator-authored semantic scope](#curator-authored-semantic-scope)).
- `title` (required for a new invariant: single-line rule name, at most 80 characters; see [Invariant entries](#invariant-entries)).
- `admission`, `status`, `invariant_id`, `supersedes`, `proofs` and `replace_evidence` (see [the writer's input sections](#the-writers-input-sections)).

Author a joint obligation as a `family` item in `records`, never as an entry key: supply `title`, `guarantee`, `members` (invariant IDs or `handoff:<entry id>` handles), `routes` and `admission` (`joint_guarantee` plus justification). Never copy member statements as the guarantee; only an authored declaration creates a family. To change a stored guarantee or member list, update the family by `id` and add a `history` row.

A `changed` family row requires `effect`, one of `restore`, `clarify`, `introduce`, `strengthen`, `weaken`, `replace`, `split`, `merge` or `retire` (the invariant `changed` vocabulary). The writer refuses `changed` without `effect`, refuses `effect` on `assigned`, `rerouted`, `no_impact` or `retired`, and fills the family's own `revision` beside each examined member's revision.

**External documents** are card sidecar references: `{"kind": "external", "document": {"document": "<URL or name>", "version": "<revision, when known>"}}`. Never store an external document as a repository path with a Git blob; the writer keeps no external-source manifest and ignores `family` and `external_sources` entry keys.

## Where entries become knowledge files

Knowledge files in the memory repository are canonical. Before interpreting stored record formats, read [knowledge use](../reference/knowledge/use.md#bind-and-complete-the-knowledge-read) for naming and opening governing knowledge and source.

- **Records:** one JSON file each at `knowledge/<kind-dir>/<ID>-<slug>.json` (optional `.md` beside it), schema `ar-<kind>/v1`. An invariant carries `statement`, `applicability`, `conditions[]`, `exclusions[]`, `supersedes[]`, `revision`, `admission`, `origin`, `writer`, optional `title`, and `status` only when `retired`. Realizations, proofs, families and decisions live in their own files; each relationship is written once on its owner's side.
- **IDs:** minted by the writer as `<KIND>-<6 Crockford base32>` (e.g. `INV-7K3F9Q`; prefixes `INV FAM DEC INC ASM LIM FLM SCN DGN TRM`, plus `RLZ`/`PRF` for sidecar entries; some existing IDs have 8 characters).
- **Realizations (`realizes`):** written to `onboarding/<path>.json` with `id`, `invariant`, `anchor` (`{locator, blob, content}`, omitting `path`), `role` (`primary-authority`, `enforcement`, `propagation-persistence`, `support`, `presentation`, `unclassified`; `incidental` writes as `support`), `rationale` and optional `origin: {leaf, handoffEntry?}`. Locator shapes: `{kind: symbol, name}`, `{kind: line_range, start, end}`, `{kind: file}`.
- **Proofs (`proves`):** written to the test file's sidecar with `id`, `invariant`, `anchor` (test symbol or line range) and `facet`.
- **Origin and canonical format:** `origin` names `task`, `leaf` or `wave`, and optional `handoff`, `handoffEntry`, `legacyId`. All JSON files use canonical UTF-8, two-space indent, sorted keys, identified entries sorted by `id` and one trailing newline (`agents-remember knowledge-format [--check]`).

### Family routes

A family record owns `routes`: repository directories where its members' code lives. Overviews never list families. The curator places routes; nothing assigns them automatically.

- **Coverage & Non-empty:** every `realizes` entry of every member lies under at least one route, and every route holds at least one such entry (`proves` entries do not count).
- **Place routes as deep as makes sense:** use local subtrees instead of one broad parent like `mcp/`; use `.` only when a realization file sits at the repository root.
- **States:** `unrealized_family` (no member has a realization) waives Non-empty; live families with `routes: []` violate Coverage; retired families are exempt. Added routes must exist at C; a carried route whose directory is gone is a route-maintenance finding.

Before using a family-route finding to decide whether writing, merging or publication may proceed, read [worklist and gate response blocks](../reference/curator/worklist.md#worklist-and-gate-response-blocks) and use the returned judgment and each finding's declared treatment.

`agents-remember knowledge-routes <memory root> --code <code checkout>` prints each family's routes, state and a non-writing `mechanical` suggestion (starting from realization directories and collapsing siblings only when a parent holds family code alone). `knowledge_integrity_check`, `memory_quality_check` and `agents-remember knowledge-validate` run the route rules.

## The writer's input sections

Below, B is the base code tree and C is the candidate code tree.

`agents-remember knowledge-ingest` and the mounted `knowledge_write` share the leaf enclosure contract and one curator file writer; repository foundation tasks use [the repository foundation detail](../reference/curator/repository-foundation.md) with this same writer. The memory tree must hold the knowledge layout marker.

For a leaf run, `knowledge_write` and `knowledge-ingest` resolve `<enclosure>/knowledge-worklist.json` on demand in memory when absent or stale without persisting it (`memory_quality_check` and `agents-remember knowledge-worklist` own persistence); an unreadable or malformed worklist refuses fail-closed until recomputed with `agents-remember knowledge-worklist --contract <contract>`. Submit directly with `commit: true` once ready (atomic on refusal; reserve `commit: false` for exploratory checks).

The writer refuses a row that cannot govern a changed invariant revision or family guarantee (name the `changed` row again), and refuses an itemless `still_rejected`, `planned:` or `hunk:` subject; a record first authored in this leaf needs no row unless an item names it. A `raise` needs no item; wave and crossing owners have no leaf worklist. A refused run writes nothing and reports planned counts only.

**Crossing-sync dependent conflict:** resolve through `knowledge_write` using the master's series contract as `contractPath`, the open `<task-id>-crossing-<n>` as `crossing`, `authorizationRef`, `handoffName`, `handoff` and `commit: false` to plan or `commit: true` to apply. Give `handoff.records` an item with `key`, `kind: dependent`, the existing `id` and `fields` holding resolved `stands_on` links and `confirmed: {task, role, statement}`.

**A `raise` the CLI cannot publish:** `knowledge-ingest` writes a raise's question through trusted Model Context Protocol (MCP) authority settings. When settings are missing, unreadable, point to another coordination root, or are blocked by the checkout guard, it refuses the whole batch and publishes nothing, naming the cause and the working route: call mounted `knowledge_write` with absolute `contractPath`, absolute `handoffPath`, `handoffName` and `authorizationRef` (`--config` does not exist).

**Grouped uncovered paths & generated copies:** for identical changes at uncovered paths, judge the representative once (the row binds all grouped paths and candidate blobs). Two card-bearing paths keep separate items, and covered paths are never grouped. Equal copies declared in `generated-copies.json` need no unexplained row; a hand-edited copy keeps its item naming the canonical file. Ordinary non-generated files keep their obligations.

**Broken links & stale reconsiderations:** a `link_target` item stays open until the writer restates or removes that broken target key (no history row answers it). A `refresh_not_current` candidate is answered by a `still_rejected` row naming the item in `items` (with optional `repoint`), closing once current at C. A stale reconsideration refusal is cleared when you recompute the worklist and judge its current item.

**By-design choices:** record a rejected simplification or workaround as a decision whose chosen option is the current design, with the rejected alternative and its reason, not as a gap or later work.

Input shape: a bare producer entry list, or `{ "entries": [...], "records": [...], "history": [...] }`.

### Invariant entries

An entry with `target`, `admission` or `invariant_id` authors one invariant from its verbatim `statement`. An entry with none of the three is a ruling and writes only when a `records[]` item names it in `entry` (storing its evidence in that record's `origin`); unattached rulings or `proofs` on a ruling refuse the run.

- `scope` and `admission: {criteria, justification}`: required for a new invariant.
- `title`: required for a new invariant (single line, trimmed, at most 80 characters). Updates via `invariant_id` on an untitled rule succeed with a note in `notes`; changing only `title` keeps the revision.
- `status`: `retired` only (omit otherwise; never write product-derived state words; see [Curator](../roles/curator.md#curator) and [Decision records](#decision-records)).
- `invariant_id`: stored `INV-...` or `"handoff:<entry id>"` authored in the same document (runs first regardless of list order; attaching statements must match). Omit to create or reuse this leaf's record for the same entry.
- `keep`: on updates via `invariant_id`, explicitly retain unchanged base fields without restating them (see [Other authored records](#other-authored-records)).
- `supersedes`: list of `INV-...` or entry `id` values this new invariant supersedes.
- `target`: each becomes a `realizes` entry in `onboarding/<path>.json` (`incidental` writes as `support`).
- `proofs`: `[{ "test": "<path>::<name>", "facet": "<what this test demonstrates>" }]`. For Python class methods, write `<path>::<Class>::<method>` (never `<path>::<Class>.<method>`), or `{"path": "<path>", "symbol": "<Class>.<method>"}`. A class-only ID (`<path>::<Class>`) names a class, not a test method. In JavaScript/TypeScript `.test.`/`.spec.` files, a plain-string `it`/`test` joins enclosing `describe` titles and its own with ` > ` (unique bare title also resolves; evidence quotes it as `<path>::"<title>"`).
- **Line-range case proofs:** for a running JS/TS case no name reaches (`it.each`, `for` table, duplicate title, or computed title), write `"test": {"path": "<path>", "locator": {"kind": "line_range", "start": S, "end": E}}` covering the exact outermost call extent (never inner `it.each([...])`). Refusals for unresolved case names offer the exact range. Cases that do not run (`.skip`, `.todo`, `.skipIf`, `.runIf`, `.fails` on the case or enclosing `describe`) prove nothing and refuse.
- `replace_evidence: true`: replaces `origin.handoff.evidence` when this leaf authored the record (including empty replacement); without it, evidence appends. For records authored by another leaf, add a `history` row for that record so the writer appends evidence to the row's `reason` (else refused).
- **Reruns & evidence reporting:** reruns remove this leaf's earlier entries omitted from the new list (`removed`) without touching other leaves' entries. When `proofs[]` lists exact test proofs, omit bare test-file prose mentions in `evidence`. Each test named in `evidence` (`path::name` or `path -k name`) reports as:
  - `proof_written` when `proofs` supplies its facet;
  - `needs_facet` when it resolves without a facet (author a facet describing what the test demonstrates, not the rule statement);
  - `unresolvable` when absent at C, or a bare test file with zero written proofs in that file.
- **Proof visibility:** `knowledge_read` `invariant`/`family` views show `proofs`; the checklist lists unproved invariants as information. When a pass touches such a record, turn resolvable tests from `origin.handoff` into `proofs` with authored facets.

### Other authored records

```json
{ "key": "<local handle>", "kind": "decision", "entry": "<optional entry id>",
  "id": "<stored ID to update; omit to create>", "slug": "<required to create>",
  "fields": { "<kind-specific fields>" } }
```

- `kind`: `invariant`, `family`, `decision`, `incident`, `assumption`, `limitation`, `failure_mode`, `scenario`, `diagnostic`, `term`, `dependent` or `weakness`.
- `fields` never holds `id`, `schema`, `origin`, `revision` or `writer`; `entry`'s evidence lands in `origin`; link targets may use `{path, locator}`.
- **Explicit field preservation (`keep`):** when updating an existing `invariant` or `family` (in `records[]` with `id`, or an `entries[]` update with `invariant_id`), add `"keep": [...]` listing unchanged authored fields to copy from the existing base record before validation instead of restating them:
  - `invariant` allowlist: `title`, `statement`, `applicability`, `conditions`, `exclusions`, `supersedes`, `admission`.
  - `family` allowlist: `title`, `guarantee`, `members`, `routes`, `admission`.
  - Refused on new records, other kinds, empty or duplicate lists, fields absent on the base record, unkeepable identity/lifecycle/status fields (`id`, `kind`, `revision`, `status`, `owner`, `history`, `schema`, `origin`, `writer`), or any field both named in `keep` and supplied explicitly (including `scope` keys or `statement` on `entries[]`). On `records[]`, every non-empty keepable base field (e.g., `title`, non-empty `supersedes`) must be named in `keep` or supplied in `fields`; omitting scope without `keep` remains refused (`unfilled_curation_scope`); `history[]` `effect`/`because`/`reason` stay explicit.

#### Dependent records and deferrals

A `kind: "dependent"` record tracks a repository document standing on code or records. **All four deferral keys (`defer`, `redefer`, `lift`, `resolveDeferrals`) live inside `fields`** — never top-level on the record, and never author raw `deferrals` directly.

- **Confirmation write** (create/update): `fields` carries `document` (tracked path at C), non-empty `stands_on` and `confirmed: {task, role, statement}` (writer stamps commit and resolves links at C). Link shapes:
  - `{"kind": "anchor", "anchor": {"path": "<file>", "locator": {"kind": "symbol", "value": "<name>"} | {"kind": "line_range", "start": <S>, "end": <E>} | {"kind": "file"}}, "heading"?: "..."}`
  - `{"kind": "file", "path": "<file>", "heading"?: "..."}`
  - `{"kind": "record", "id": "<INV-... or FAM-...>", "heading"?: "..."}`
  - Never copy writer-owned `blob`, `content` or `revision` from stored `DPD-*.json`; keep flat `path`/`id` fields.
- **Incremental update (`stands_on_patch`):** when updating an existing dependent (`id: "DPD-..."`), supply `fields.stands_on_patch` instead of restating every link in `stands_on` (`stands_on` and `stands_on_patch` are mutually exclusive; new dependents must set `stands_on`):
  `{"keep_unchanged": true, "add": [...], "remove": [...], "update": [{"old": ..., "new": ...}]}` (`add`, `remove`, `update` optional; `keep_unchanged: true` required). Read current link targets from `standsOnTargets` in the curation bundle's `report` JSON (`touchedStaleDependents` and `changed_document` worklist items) without reading raw `DPD-*.json`. The writer matches `remove` and `update[].old` by canonical target identity (refusing missing, ambiguous, or duplicate targets) and re-captures every kept, added, and updated target live at C (including same-handoff record revisions); `confirmed` and any deferral keys stay explicit.
- **Single atomic confirmation + deferral write (edited document):** after editing `document`, submit one write combining `document`, `stands_on` (or `stands_on_patch`), `confirmed` with `resolveDeferrals`, `redefer` or `defer` inside `fields`, paired with a `history` row (`disposition: "changed"`; writer auto-populates `deferralIds`):

  ```json
  {
    "key": "dep-1", "kind": "dependent", "id": "DPD-...",
    "fields": {
      "document": "docs/guide.md", "stands_on": [...],
      "confirmed": {"task": "<leaf-id>", "role": "curator", "statement": "..."},
      "resolveDeferrals": ["DFR-1"],
      "redefer": [{"targetId": "DFR-2", "reason": "...", "condition": {"file": "src/a.py"}}]
    }
  }
  ```

- **Deferral ops inside `fields`:** `defer` (`{passage, reason, owner, condition: {task?, file?, note?}}`, requiring open non-master `task` and/or tracked `file` at C); `redefer` (`{targetId, reason, condition, passage?, owner?}`); `lift` (`{targetId, reason}`, deferral-only write paired with `disposition: "deferral_lifted"`); `resolveDeferrals` (open `DFR-...` IDs, only with `confirmed` on an edited document).
- **Unedited document guard:** confirming an unedited document refuses while open deferrals remain.
- **Deferral-only write:** omit `confirmed`, `stands_on`, `stands_on_patch` and `document` from `fields` (`defer`, `redefer`, `lift`; never `resolveDeferrals`). Advances `revision` without touching `stands_on`/`confirmed`, paired with `history` disposition `"deferred"`, `"re_deferred"` or `"deferral_lifted"`.

### History rows

A history item is `{subject, disposition, reason, items?, ...}`. Omit `items` unless a section below asks for it; the writer fills the worklist item IDs the row answers.

Minimal valid `history[]` entry (`because` is always a JSON list, never a bare string):

```json
{
  "subject": "INV-...", "disposition": "changed", "effect": "clarify",
  "reason": "Clarified invariant wording after code edit.",
  "covers": [{"id": "RLZ-..."}], "because": ["DEC-..."]
}
```

#### Invariant cover fields

Invariant rows add `covers`, `effect` and `because`. Each cover is: an entry ID (re-anchored at C); `{id, locator}`; `{id, rationale: "<text>"}` (revises a realization's rationale in place, keeping its ID; may pair with `locator`; proofs have `facet`, not rationale); `{id, remove: true}`; or `{handoff: "<entry id>"}` (covers all entries this list wrote for the subject).

#### Preserve changed-invariant rows

While a leaf's invariant revision differs from the parent line's, its `changed` row governs: a later `no_impact`, `moved` or `extended` row for it is refused (`R09-history-rows`, open `touched_invariant`). Re-naming a row replaces it and its covers, so always restate every earlier cover plus any new entry covers (leaving one out reopens the item).

- **Correct `effect`/`because`/`reason` or update covers at an unchanged revision:** name the `changed` row again with all prior and new covers (accepted only for the revision step the earlier `changed` row made).
- **Move an entry to another file on a changed invariant:** write a `moved` row with `path` cover first, then re-name the `changed` row in a second run covering every touched entry at its new path.
- **Change meaning again:** edit the record and write a new `changed` row (one `changed` row per revision step).

#### Family judgments

A family row adds `examined` (every member ID at its current revision). The leaf's latest row about a family answers both `reached_family` (via `examined`) and `family_route_condition` (via `rerouted`, `assigned`, `changed` or `retired`, never `no_impact`):

- `changed`: guarantee changed (also answers route changes made in the same leaf; note route work in `reason`). Needs `effect` as stated in [the authored-key section](#the-curators-authored-keys-beside-the-thirteen-fields).
- `assigned` / `rerouted`: routes changed without changing the guarantee.
- `no_impact`: record unchanged.

While a family's guarantee differs from the parent line's (`guarantee-changed`), only a `changed` row answers it (later `no_impact`/`assigned`/`rerouted` fails `R09-history-rows`). Likewise, after `assigned`/`rerouted`, re-name that disposition rather than `no_impact`.

#### Onboarding judgments

An onboarding row has subject `onboarding:<source path>` or `onboarding:<route>/overview` (`onboarding:overview` for root). Its disposition is `updated` when the card or overview was brought up to date — requiring a counted change between memory base and candidate (Markdown, or its sidecar's `references` beyond mechanical anchor fields; `realizes`/`proves`-only edits do not count, and the writer refuses an `updated` row without one) — or `no_impact` when the reviewed file needs no change, and nothing else. Name `subject`, `disposition` and `reason`; the writer binds every covered source file with each file's blob at the code candidate (`sources`). When a covered file changes again after the row was written, the item reopens: name the row again. Rows without `sources` stay valid in closed history but answer nothing in open history.

#### Membership judgments

Answers `unassigned_invariant` (a live new or detached invariant not listed in any family) when it belongs to no family: subject `membership:<INV-ID>`, disposition `no_family`, `considered: [<FAM-IDs examined, may be []>]` at the invariant's current revision. Listing the invariant in a family removes the item; the writer refuses `no_family` if any family lists it.

#### Other record judgments

Answers `touched_record` for a base `decision`, `incident`, `assumption`, `limitation`, `failure_mode`, `scenario`, `diagnostic`, `term`, `weakness` or `dependent` whose JSON or Markdown changed (new records and `raise`'s `under_reconsideration` raise nothing): subject `<ID>`, disposition `changed` (with `effect`), `retired` (`effect: "retire"`), or `no_impact` (plus `because` when applicable). Carries evidence for foreign-authored records.

#### Planned effects

Answers `planned_untouched` (a declared `expectedKnowledgeEffects` entry not delivered by a `changed`/`deleted` row; `no_impact` never delivers it): subject `planned:<declared subject>#<effect>`, disposition and `ref`:

- `realized_elsewhere`: `{row: "ROW-..."}` or `{invariant: "INV-..."}` (must exist);
- `deferred`: `{requirement: {task, packet, id, version}}` or `{leaf: "<leaf id>"}`;
- `dropped`: `{decision: "<at>"}` matching exactly one decision entry in the leaf task document.

#### Changes with no invariant

Answers `unexplained_hunk` or `unexplained_file` in a covered file when no invariant applies: subject from `facts.row` (`hunk:<item id>` or `file:<path>@<blob>`), disposition `no_invariant`, `reason` explaining why. Alternatively, attach a `target` to a live invariant (`invariant_id`, never retired) or author a new invariant. Delete-only hunks admit only `no_invariant`. An item in an uncovered file is answered by the file's onboarding trace (its current `onboarding:<path>` row; a counted change of its card alone never answers), not by this row.

#### Reconsidering a rejected alternative

Answers `reconsideration_candidate` (a decision's `reconsider_on` target changed): subject `reconsider:<DEC-ID>#<alternative index>`, disposition:

- `still_rejected`: rejection holds (`reason` cites the item's facts). The writer refreshes fired links (`requirement` to `latestApproved`, `anchor`/`anchor_stale` re-anchored at C) and bumps the decision's revision once. If the target changes again after a refresh, answer the new item by naming its ID in `items`. Unmappable base anchors need `repoint` or `raise`.
- `raise`: sets decision `status` to `under_reconsideration` and appends a question to the leaf task document's `openQuestions` via `task_doc`. Refusal to publish refuses the raise and leaves the item open.

**`repoint`:** on `still_rejected`, `repoint: [{link, path, locator}, ...]` names each fired link once (0-based index in `links`) and where the code lives at C (must resolve at C, base target path known):
- For `anchor`/`anchor_stale`: base target has no image at C, and current link still holds base target or this same re-point (re-authored targets refuse).
- For `refresh_not_current`: name the item ID in `items`; current link holds that earlier refresh or this same re-point (recompute or raise otherwise).

Identical re-point reruns keep exact bytes. `reason` explains against the new target why the condition is not met; non-fired links stay unchanged. When a re-point bumps the decision revision, list the reconsideration row first, followed by `{ "subject": "<DEC-ID>", "disposition": "changed", "effect": "clarify", "reason": ... }` to answer `touched_record`.

**When the condition may be met, raise:** never reverse a decision yourself. `raise` carries no `repoint` and leaves links untouched; after recording the developer's answer, update the decision in `records` with a `changed` row citing that answer.

A `route:` target fires on `route_absent` or rerouting. Superseded decisions are never raised. When updating alternatives without restating `links`, the writer matches each stored link by unique old option text (restate `links` if renamed or ambiguous; never rely on index). A same-leaf `still_rejected` refresh with no fired item restores a current base link.

#### Consolidation judgments

Consolidation tasks declare `consolidationList` (`families`, `rules`) in the task document, generating `consolidation_target` items:

- `stands`: confirms accuracy with unchanged meaning/entries (adding a missing `title` keeps revision and uses `stands`) and a concrete one-line `reason`.
- `unresolved`: records an unresolved contradiction or failing proof test in `reason` without modifying the record (closes both `consolidation_target` and any existing item on that subject).
- Proof evidence on every invariant row: `testsRun`, `testsNotRun` (with reason), or `noProofRecorded: true`.
- Corrections use ordinary dispositions (`changed`, `extended`, `moved`, `deleted`, `rerouted`, `assigned`, `retired`); one row closes overlapping listed/reached items. `stands` and `unresolved` apply to invariants and families only.

### Local handles

`"handoff:<key>"` references any record authored in the same document by entry `id` or record `key` anywhere an ID is accepted (`members`, `subject`, `examined`, `supersedes`, links).

### Values filled by the writer

- **IDs & anchors:** IDs mint automatically (reruns reuse `origin.handoffEntry`); anchors resolve at C with `blob` and `content` (symbols must bind uniquely).
- **`revision`, `origin` & `writer`:** `revision` increments once when meaning differs from base (`admission`, `status`, `origin`, `writer`, `title` are not meaning). `origin` records task/leaf/handoff/evidence. `writer` stamps caller role/harness/model/effort/seat/task/owner/time from launch binding (never from input; unresolved values read `unknown` with reason); history files track `written` and closeout `review`.
- **History & canonicalization:** writer fills row IDs, subject/member revisions, cover `before`/`after` anchors (updating entries in place), onboarding `sources` (`{path, blob|absent}` at C) and canonical JSON formatting. Every history row must agree with the resulting tree; if a later run or sync moves a revision/anchor, re-name that row in `history` (keeping `changed` and `effect` on changed families).

### Checks performed by the writer

- Validates the entire resulting tree with the knowledge validator; any problem or refusing violation refuses the whole run and writes nothing.
- Report-only findings and writer-deferred rules (family route rules plus `R13.3-governs`, `R27.2-existing-record`, `R04.1-carried-route-absent`, `R04.4-unrealized-family`, `R22.6-carried-stale`) report inside the writer so leaves can stage repairs across runs, while commit/closeout routes refuse them.
- Without `--commit` (`commit: false`), runs plan, validate and report without writing files. `--authorization-ref` must be non-blank.

## Admission of new records

A record is **new** when its ID is absent from every comparison base and it is not an export (an exported invariant/family derives its ID from `origin.legacyId`; decisions are never exports). Every new invariant, family and decision requires `"admission": {"criteria": [...], "justification": "<one sentence>"}`. Code changes alone never justify a record: local facts stay prose under "Boundaries" in the card.

| Record | Criterion | Meaning |
| --- | --- | --- |
| invariant | `spans_locations` | realized in two or more files (checked via `realizes`) |
| invariant | `guarded_by_test` | at least one `proves` entry names it (checked) |
| invariant | `family_guarantee` | needed to state a family's guarantee |
| invariant | `prevents_costly_mistake` | guards a plausible, costly error named in justification |
| family | `joint_guarantee` | members together promise what none promises alone |
| decision | `real_alternatives` | at least one real alternative was weighed |
| decision | `constrains_future_work` | choice binds later work |

- **Refused:** `legacy-unassessed`, empty `criteria`, provenance-only justifications (task/leaf/ruling/commit/date labels instead of substantive words), or unsupported `spans_locations`/`guarded_by_test` claims. Retired records are exempt.
- Before judging admission findings for non-new records, read [worklist and gate response blocks](../reference/curator/worklist.md#worklist-and-gate-response-blocks).
- **Demotion:** move local statements into card prose and retire the record with a `deleted` row (`effect: "retire"`; file remains). Reviewers judge justification plausibility.
- **Examples:** Admitted — `spans_locations` naming both realizing modules; `real_alternatives` stating the rejected option and why. Refused — justification `"introduced in leaf"` or `guarded_by_test` without a `proves` entry. Local — single-file behavior stays in that file's card prose.

## Decision records

A `records` item of `kind: "decision"` preserves a choice that **keeps governing code** and its weighed alternatives. Required `fields`:

- `context`: situation forcing the choice.
- `alternatives`: at least two in fixed order, each `{option, status, reason, reconsider_when?}` (`chosen`, `rejected` or `deferred`): **exactly one** `chosen`; every `rejected`/`deferred` states prose `reconsider_when`.
- `consequences`, `decider`, `supersedes` (`DEC-...` list), `admission` (`real_alternatives` or `constrains_future_work`).
- `status`: starts `active`. Never store `superseded` (derived from a later decision's `supersedes`); `under_reconsideration` is set only by a `raise` row.
- `links`: each `{relation, target, alternative?}`:
  - Governing links (`explains`, `constrains`, `motivated_change_to`): link every governed record, `route:<dir>`, anchor (`{path, locator}`) or requirement (`{task: {repository, path}, packet, id, version}`; unresolved endpoints report in `requirementEndpoints` without refusing). Missing governing links are reported.
  - `reconsider_on`: names the target whose change reopens `alternative` (0-based index of a `rejected`/`deferred` option) in the worklist.
- Attach to an `entry` to carry ruling/requirement evidence into `origin.handoff`.

The validator refuses fewer than two alternatives, zero or multiple `chosen`, missing `reconsider_when` on `rejected`/`deferred`, stored `superseded`, invalid or `chosen` `reconsider_on` index, or reordered linked alternatives against the memory base.

**Lifting decisions:** at closeout, lift developer rulings and requirement-packet choices between real designs that constrain code/knowledge beyond the leaf, carrying only the alternatives actually weighed (never invent alternatives). Task-local choices (leaf ordering, fixtures, rebinds) stay in the task log; Curators record and link decisions, never reverse them.
