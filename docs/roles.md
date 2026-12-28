# Roles and role agents

Agents Remember runs work on a code repository through role agents. Most role agents run as chats
of a harness that the host (Paseo) runs in one role for one assignment; a Curator configured with
the user-layer `"curator-pipeline"` harness instead runs as a detached native guided-curation
process (`_curate-execution`) with no Paseo chat (and refuses read-only before mutating memory
whenever formal verification applies, routing the leaf to a full-capability Curator seat). This page names the roles and
tells how you start work and who coordinates it. It also tells what a role agent receives at its
start, how role agents send messages, and where their questions reach you.

Related pages:

- [Workflows](workflows.md) follows a task from your request to its landing.
- [Dashboard](dashboard.md) describes the pages and controls that show role agents.
- [Harnesses](reference/harnesses.md) describes the settings that choose a role agent's harness
  and model.
- [MCP tools](reference/mcp-tools.md) lists every argument and answer of the tools named here.

## The roles

The product has nine roles. A role agent holds exactly one of them.

| Role | What it does | Works on |
| --- | --- | --- |
| Architect | Speaks with you, writes the requirements and the plan for your approval, creates the task documents and hands the work to a coordinating role agent. | no task document |
| Orchestrator | Coordinates one sprint when two or more of its masters are worked on at the same time, or when you ask for one. It starts one Manager for each master. | one sprint |
| Manager | Coordinates one master: it starts the role agents of each task, decides the order of the tasks, and closes out and lands them. | one master |
| Worker | Builds one task in the task's code worktree and writes one report. | one task |
| Consolidator | Reads the rules and families that a [consolidation task](#a-consolidation-task) lists again against the code, runs the tests they name as proof, and leaves each standing, corrected or unresolved. It changes no code. | one task |
| Reviewer | Reviews one task against its requirement and records a verdict with its findings. It reviews the code change and the memory change. | one task |
| Curator | Brings the memory of the code repository in line with the reviewed code change of one task. | one task |
| Investigator | Looks into one question that belongs to no task and writes one report. It changes no code, no memory and no task document. | no task document, one sprint, one standalone master, or one sprint and one of its masters |
| Bootstrap | Sets up one code repository for a new user. It is the role of the first run. | no task document |

Three names stand beside the roles:

- The role settings accept a row `review-presenter` for the explainer of the review page. It is
  not a role, and no start accepts it.
- The role settings accept a row `consolidation-reviewer` for the Reviewer of a consolidation
  task. It is not a role, and no start accepts it; see
  [A consolidation task](#a-consolidation-task).
- The explainer is not a role agent. [The review page and its explainer](guides/review-page-and-explainer.md)
  describes it.

## Start work

You start work in one of two places: the chat of a role agent, or the role launcher of the
dashboard.

### The role launcher of the dashboard

The role launcher of the dashboard starts a role agent in one of nine roles: Architect,
Bootstrap, Investigator, Orchestrator, Manager, Worker, Consolidator, Reviewer or Curator.
[Dashboard](dashboard.md) describes its controls.

The Bootstrap role is the first run's free agent: it sets a repository up and starts no other
role. Every later role agent starts from the launcher too, or from a role agent that may start it.
A chat outside Agents Remember holds no role and calls no tool of Agents Remember; the launcher is
the way in.

A role agent that the launcher started has no parent, that is, no role agent that started it. It
puts its questions to you in its own chat.

### The Architect

You speak with the Architect in its chat. The Architect asks which outcome you want and which
code repository it concerns. It writes the requirements as requirement packets and asks for your
approval before it creates the tasks. It answers a message of yours before it continues other
work.

A message in the Architect's chat that begins `From <role> · <task> · agent <id>` comes from a role
agent. The Architect's instructions tell it not to take such a message as your answer or as your
approval.

### What a start selects

Every start names a role. The role decides which task documents the start selects:

| Role | Sprint | Master | Task |
| --- | --- | --- | --- |
| Architect | no | no | no |
| Bootstrap | no | no | no |
| Investigator | optional | optional, alone or with its sprint | never |
| Orchestrator | yes | no | no |
| Manager | when it commands the master | yes | no |
| Worker, Consolidator, Reviewer, Curator | when it commands the master | yes | yes |

A master that no sprint commands is a master in its own right: its start names the master and no
sprint. When a sprint commands the selected master, the start names that sprint, and no other. A
sprint named for a master that no sprint commands is refused, and the refusal says that the master
stands on its own. The selected task must be a task of the selected master. A start of a Worker, a
Consolidator, a Reviewer or a Curator is refused with `intent-review-open` until the task's intent review is `go`;
see [Workflows](workflows.md#the-intent-review-before-a-task-starts).

A start may name the harness (argument `agent`), the model, the effort and feature values for this
one role agent, or ask for the role's step-up. `role_start` names no permission mode. The mode of
the chat follows the same rule everywhere: use a launcher-chosen mode first; otherwise use the mode
named by an applicable host profile, then the mode named by an applicable settings row; if neither
applies, use the host-advertised default when the harness's modes are known and the host advertises a
default; if no mode applies, send no mode field. The role settings decide the harness, model and
effort; see [Harnesses](reference/harnesses.md).

### Which role agent starts which

A role agent starts another role agent with `role_start` and becomes its parent:

- An Architect starts an Investigator, an Orchestrator, a Manager, a Worker, a Consolidator, a
  Reviewer or a Curator.
- An Orchestrator starts a Manager, a Worker, a Consolidator, a Reviewer, a Curator or an
  Investigator under its own sprint.
- A Manager starts a Worker, a Consolidator, a Reviewer, a Curator or an Investigator under its
  own master.

The product runs one start at a time. A second call waits up to 60 seconds for the first start to
end; after that it is refused, and its answer says to call again with the same arguments.

## Who coordinates

The instructions of the roles set the duties that this section describes; the product checks who
may start whom ([Which role agent starts which](#which-role-agent-starts-which)). Three roles
coordinate, each in its own scope:

- **The Architect** keeps the conversation with you. For work inside one master it starts one
  Manager. When two or more masters of a sprint are worked on at the same time, it starts one
  Orchestrator on the sprint. It coordinates the role agents of a task itself only when you tell
  it to.
- **The Orchestrator** coordinates one sprint. It starts one Manager for each master, and it
  decides ordinary readings of a requirement and operational matters itself.
- **The Manager** coordinates one master. It decides the order of its tasks, the starts and
  replacements of role agents, and operational problems. It also decides the reading of a
  requirement within its meaning, the checks around a landing, and the closeout and the landing
  of its tasks.

A Manager sends upward only matters reserved for the Architect (such as first reports, qualifying
skeletons, changes to what a requirement asks, rounds beyond the settings limit, step-ups with no
configured model, a second infrastructure failure of the same kind, effects outside its worktree,
scratch folder or task, closeout exceptions, and publication-owner actions) and questions that need
your decision. An Orchestrator forwards those Architect matters unchanged alongside questions that
need your decision; qualifying skeletons keep their direct route to the owning Architect.

The Architect performs no step of a landing. The one exception is the closeout of a task when you
told the Architect in its chat to coordinate the role agents itself: it then runs the closeout
only with your approval of that commit, or with an authority that you delegated for the master and
that the task document records. The Architect may check, measure, and run tests and builds
itself, on a copy and never in the worktree of a task. The build, the review and the memory
update of a task stay with its Worker, its Reviewer and its Curator.

### The order on a task

The Manager starts the role agents of a task in this order:

1. **Build.** The Manager starts the Worker. The Worker builds the change in the task's code
   worktree and freezes a [candidate](concepts.md#candidate): it stops changing the code and
   writes a report that names the frozen state.
2. **Code review.** The Manager starts the Reviewer when the Worker freezes its candidate. The
   Reviewer records a verdict. The Worker repairs each finding and freezes again, until the review
   passes.
3. **Final checks.** When the code review has passed, the Worker runs the checks the requirement's
   Final checks section lists, once, on the tree that passed, and reports each check, its command,
   its result and that tree to the Manager and the Reviewer. A failed check becomes a sealed
   finding: the Worker repairs it, the same Reviewer reviews that point, and the failed check and
   the focused tests of the repair run on the new tree. The full run is not repeated; for a failed
   multi-step run, the step that failed is the check. A requirement whose section lists none owes
   no final-check report.
4. **Memory update.** The Manager starts the Curator when the code review has passed, alongside the
   final checks. The Curator brings the memory in the task's memory worktree in line with the
   reviewed change, and the Reviewer reviews that memory change.
5. **Closeout and landing.** The Manager closes out the task and lands it; see
   [Workflows](workflows.md#closeout).

With `role_start_set` the Manager starts the three in one call: the Worker opens, and the Reviewer
and the Curator are [held](concepts.md#held) on disk (`hostAgentExists: false`) until a first
message opens each. The call's `reviewer_message` opens the Reviewer at once. Whereas a held
Paseo-hosted seat stores `replayRequest` in its receipt and creates a Paseo chat when opened, a
held `"curator-pipeline"` Curator stores `pipelineLaunchSpec` in its receipt and opens only on a
Reviewer `role_message` carrying verified code-review `PASS` and `handoff-check` intake (premature
or non-Reviewer messages are refused).

The Worker, the Reviewer and the Curator hand their work to each other directly with
`role_message`. The frozen candidate goes to the Reviewer, the verdict with its findings to the
Worker, the passed candidate to the Curator, and the memory change back to the Reviewer. The
Manager reads their reports. It hears from the three on named occasions only, such as a question
for you, a limit, a disagreement, or readiness for closeout. A guided-pipeline Curator delivers its
finished memory candidate directly to the leaf's live Reviewer with `role_message` (recording
`pendingDelivery` with live-Manager fallback if delivery fails) and processes verified memory-review
verdicts rather than interactive chat turns.

Each of the three marks its own step of the task document `done`, with a one-line note, when its
part is finished.

### A consolidation task

A consolidation task reads the memory again against the code. It is a task like any other, with a
code worktree, a memory worktree and a scratch folder, in a master of its own that is made off
`main` on your request; nothing starts one on its own. Its task document names the list of the
pass in `consolidationList`: families and rules by their ids. The list is written before any role
agent starts, and the `knowledge_read` view `consolidation_proposal` proposes lists, for a
finished master, for a family or a folder, or, with nothing named, the families longest without a
consolidation.

Its role agents are a Consolidator and a Reviewer. It has no Worker and no Curator. With
`role_start_set` the Manager names a `consolidator` seat in place of the `worker` seat: the
Consolidator opens, and the Reviewer is held until the Consolidator's hand-over reaches it. The
Reviewer of a consolidation task takes the settings row `consolidation-reviewer`; a field that row
leaves empty comes from the Reviewer's row, and a model that the start names wins over both.

For each listed rule, and each rule of a listed family, the Consolidator reads the rule, its
family's guarantee, its decisions and the code and tests its card entries name. It runs the tests
the rule names as proof, and no others, and leaves the code worktree as it was. Each listed record
then gets one row in the task's history file: `stands` with its reason and the tests that ran,
a correction with the rows that change asks for, or `unresolved` when rule and code contradict
each other and the Consolidator cannot tell which is wrong. The knowledge gate holds the closeout
until every listed record has its row. The Reviewer reviews the memory change and each `stands`
row against its reason; the Consolidator publishes the coherence record of its task. After a
closeout with a passed memory review, the revisions the pass wrote, or read and left as they were,
read **consolidated**; a rule with an `unresolved` row keeps its state. A pass that changes no
record lands its history file alone.

A review takes a limited number of rounds. A round is one review of a candidate, of the code or of
the memory, that the task document records. The limit is five, unless
`orchestration.loops.defaults.maxRounds` in the user settings file names another number. A round
beyond the limit needs the approval of the Architect or yours: the Manager asks for it up the
chain of parents, and the task document records the approval and whether the Architect or you
gave it. A requirement's final checks are no round: they run once after the code review passes
and do not count under the limit.

### The Investigator

An Investigator takes one question that belongs to no task. An Architect, an Orchestrator or a
Manager starts it, or you start it from the role launcher. It reads what it needs and writes one
report. It edits no code, changes nothing in a memory repository, changes no task document and
starts no role. The product refuses a further Investigator for a selection while eight
Investigators of that selection are not closed.

### Helpers inside a harness

A role agent may use the helpers that its own harness offers, often called sub-agents. Such a
helper is not a role agent: it holds no role and starts none. The instructions of every role say
that a helper runs on the model of its role agent unless you name another.

A helper calls the tools of Agents Remember on the [seat server](concepts.md#seat-server) of its
role agent. The role agent and its helpers share that server, so a long call of one of them
slows the calls of the others.

## What a role agent receives at its start

The first message of a Paseo-hosted role agent holds its Tier-1 instructions and a slimmed
projection of its handover:

- The instructions are the role capsule, compiled under three-tier progressive disclosure: the
  role-filtered shared rules from `core/every-role.md`, the text of the role, and the text of one
  operation, placed first as a static cacheable prefix. Short `detail/` and `skill/` links resolve
  through the `Link roots:` line in `## Launch Context`, and core MCP refusals append on-demand
  `skill://` recovery pointers. [Role capsules](reference/role-capsules.md) describes it.
- The handover names the assignment: the selected task documents, the working folders, the report
  folder, the parent, and how to reach the other role agents of the task. The first message
  carries a slimmed inline wire projection (deduplicated reader arguments, the active bound
  document, and compact fields); the complete handover object stands in `.handover.json`.

For a Paseo-hosted role agent, the start also gives it its tool server, `agents-remember-task`. The harness starts
it as a [forwarder](concepts.md#forwarder), which joins the role agent's one
[seat server](concepts.md#seat-server). The first forwarder starts the seat server, and the seat
server ends by itself when it has been idle for 30 seconds.
[The host](host.md#the-tool-server-of-a-role-agent) describes it.

Before delivering the first message to an eager harness (and when opening a held seat), the start
confirms that a live attached `agents-remember-task` server matches the seat's `(agentId, requestId)`
with no foreign or unreadable bindings, retrying once under a fresh agent id on failure and
archiving both attempts if confirmation still fails. Harnesses that spawn the forwarder under their
own process tree confirm with `ancestryChecked: true`; daemon-backed harnesses whose seat-neutral
external spawner runs outside the harness subtree confirm on an exact-1 live attached match after
verifying zero foreign-seat ancestor `PASEO_AGENT_ID`, recording
`ancestrySkippedReason: "external-mcp-spawner"` (or, on seat creation when a
discovery-then-disconnect external spawner disconnects its short-lived forwarder and leaves an
exact-1 live detached seat server outside the harness subtree across a 1.0-second settle window,
`ancestrySkippedReason: "external-mcp-spawner-detached-seat"`) alongside
`ancestrySkippedReason: "proc-unavailable"` for hosts without `/proc`. When a supervised external
daemon runs under a capability-protected same-UID ancestor (such as `systemd --user` holding
`CAP_WAKE_ALARM`), confirmation skips same-UID ancestors whose `/proc/<pid>/environ` returns
`EACCES` due to permitted capabilities the reader lacks and discloses them via
`bindingConfirmation.skippedAncestors` (`reason: "capability-protected"`, omitted when empty), while
all other unreadable same-UID ancestors continue to refuse with `unreadable-binding`.

The product stores this message before it sends the start. Launch files lie in the folder
`role-launch` of the role agent's report folder. For a role agent of a task, each name begins with
the id of the task, the role and the request id of the start. The request id is the UUID that
names one start, the argument `request_id` of `role_start`; a repeated call with the same request
id reaches the same role agent.

| File or folder | Content |
| --- | --- |
| `.handover.txt` | the text of the first message |
| `.handover.json` | the complete handover object |
| `<stem>.details/<source_path>` | nested folder of write-once frozen copies of the skill's step-detail reference files linked under `detail/` (older launches wrote flat `.detail-<sha256>.md` files) |
| `.opening-message.md` | write-once sidecar when a direct opening message exceeds `orchestration.roleMessageLimit` (default 1,000 characters), with a truncated preview and pointer line inline |
| `.held-batch-<sha256>.md` | write-once sidecar when a held seat's opening message batch exceeds `orchestration.roleMessageLimit`, with a truncated preview and pointer line inline |
| `.step-up.json` | takeover material when a launch carries step-up context |

The first message ends with a trailing `AR handover artifacts:` line that gives the paths and
SHA-256 digests of `.handover.txt` and `.handover.json`, keeping the static prefix cacheable. The
line tells the role agent to read the files again whenever its assignment has left its context.
The answer of `role_start` names both handover files (`handoverArtifactPath`, `handoverFilePath`),
and the whole result in `log` also names `reportPath`.

A native guided-pipeline Curator (`"curator-pipeline"`) receives no Paseo chat, no
`agents-remember-task` seat server, and no `.handover.txt` or `.handover.json` launch files. Its
execution receipt stores `pipelineLaunchSpec` (profile, contract and workspace paths) rather than
a Paseo `replayRequest` field, records `hostAgentExists: false`, writes its canonical summary
report to `notes/reports/role-launch/<leaf-id>-curator-<request-id>.md`, and keeps per-round
scratch artifacts and `runner.stderr.log` under `<enclosure>/scratch/curator-pipeline/<request-id>/`.
When its profile uses `host_seat`, inner seats run with tool-server exclusion and are tracked in
`innerSeatIds` for archival.

## Where a role agent's files lie

A Worker, a Consolidator, a Reviewer and a Curator work in the enclosure of their task. The first
start of one of them on a task creates the enclosure. Its folder is
`<coordination-root>/worktrees/<repository>/<worktree-name>-ar/` and holds:

| Entry | Content |
| --- | --- |
| `<worktree-name>/` | the code worktree of the task |
| `memory-<worktree-name>/` | the memory worktree of the task |
| `scratch/<role>/<request-id>/` | working files of one role agent |
| `role-reports/<role>/<request-id>/` | reports of one role agent |
| `task-documents/` | copies of the task's documents, with an `INDEX.json` |
| `reference/` | reference files of the task |
| `messages` | a link to the message folder of the task, which holds the messages between its role agents (see [How a long message travels](#how-a-long-message-travels)) |
| `logs/` | the records of the tool calls made in this enclosure |

The product copies a role agent's reports to
`<coordination-root>/tasks/<repository>/<master-folder>/notes/reports/<role>/<request-id>/`. A task
with a direct-execution grant has no enclosure; see
[Workflows](workflows.md#direct-execution).

An Architect, an Investigator, an Orchestrator, a Manager and the Bootstrap role agent work in the
workspace root. Each start gets its own folder
`<workspace-root>/.agents-remember/role-executions/<request-id>/` with the folders `role-reports`
and `scratch`.

## Messages between role agents

A role agent sends a message to another role agent with `role_message`. It names the recipient by
`agent_id`, or by `role` together with the task documents.

A role agent's own chat text reaches no other role agent. A role agent's results, and what it
waits for, travel by `role_message`, except that a Manager waiting on a working child or on an
already-sent developer question records that wait in its status file and ends its turn with a line
that starts `WAITING FOR <child>:` or `WAITING FOR developer:`, and sends no `role_message` for
the wait.

### How a long message travels

A message has a short part and a full part. The argument `text` is the short part. It wakes the
recipient: it says what the message is about and what the recipient does with it. The full part
travels in a file, through two arguments:

- `body` takes a text of any length.
- `attach` names existing files.

The product files every message whole in one message file. The file holds the sender, the
recipient, the text, the body, and each attached file with its SHA-256.

The recipient receives these lines in its chat:

1. One line that names the sender: `From <role> · <task> · agent <id>`.
2. The text.
3. For a message with a body or an attachment, a last line that names the message file:
   `Message file: <path> (SHA-256 <hash>)`.

The recipient opens the named file and reads the full part there.

The argument `text` holds at most 1,000 characters. The key
[`orchestration.roleMessageLimit`](reference/settings-json.md#orchestrationrolemessagelimit) of
the settings changes this number. Only the text counts: the line that names the sender and the
line that names the message file do not. A longer `text` is refused with `message-too-long`, and
nothing is delivered. The refusal names the length of the text and the limit, tells the sender to
send a shorter `text` and put the full part into `body` or `attach`, and appends a
`See skill://agents-remember/skills/l-01-agent-lifecycles/reference/message-handover.md#send-a-message-that-names-the-files.`
pointer to `nextAction`.

The product files each message in the message folder of the narrowest task that sender and
recipient share. Two role agents of one task share `notes/messages/<task-slug>/` in the folder of
the task's master. Other pairs share `notes/messages/` in the folder of their master or sprint.
The answer of the call names a detail file in `log`. That file holds the whole result of the
call, with the path of the message file in `messageFile` and its hash in `messageFileSha256`.

### What "held" means

A held message is stored for a recipient that cannot take it at that moment. The product delivers
it, in the order taken, when the recipient can be written to. The sender does not send it again.

The answer of the call carries the status `held`, the reason in `heldReason` and the id of the
stored message in `heldMessageId`. A message is held in these cases:

- the recipient waits at a permission prompt, where its harness asks for your permission before
  it acts;
- the start of the recipient has not finished;
- the recipient is in a turn that the host cannot write into (a turn is the stretch from a message
  that a role agent takes to the end of its answer);
- earlier messages still wait for the recipient;
- the host did not answer;
- the usage limit of the recipient's [model provider](concepts.md#model-provider) stops it.

The sender withdraws a held message with `withdraw_held_message_id`.

A message to a recipient in a turn enters the running turn where the host can steer the
recipient's harness. Where the host replaced the running turn to take the message, the answer
carries `taken` with the value `replaced` and a warning.

One recipient holds at most twenty messages. A further message is refused with `recipient-busy`,
and its `nextAction` appends
`See skill://agents-remember/skills/l-01-agent-lifecycles/reference/message-handover.md#handle-a-full-store-refusal.`.

This held-message queue and running-turn steering apply to Paseo-hosted role chats. A native
guided-pipeline Curator has no Paseo chat to steer or hold generic messages against: while its seat
is held, premature or non-Reviewer messages are refused (`scope-check-failed`) rather than queued,
and only a live Reviewer message carrying verified code-review `PASS` (`verdictRef`) and
`handoff-check` confirmation opens the detached run. Once open, `role_message` accepts only
canonical Reviewer memory-review `BLOCK` (spawning a scoped repair round on the same seat) or
`PASS` (`taken: "acknowledged-pass"`) notices and refuses other messages.

### Waiting for the answer

Without `wait`, the call returns when the host has accepted the message. With `wait`, the call
returns when the turn that consumed the message ends, or after `timeout_seconds` (300 unless the
call names another value, at most 1,800). Neither answer says that the recipient agreed with the
content.

With `wait`, the answer carries the final text of the recipient's turn in `text`. A reply that is
longer than the limit of the text is not refused. The product files the reply whole as a message
file in the same message folder, and the answer says `textTruncated: true`. The answer carries
the reply up to the [size bound of a tool answer](reference/mcp-tools.md#tool-answers): a reply
beyond that bound arrives as its beginning. The detail file that `log` names holds the whole
reply, and it names the reply's message file in `messageFile`.

## Where a question for you arrives

A role agent with a parent sends a question that needs your decision to its parent—or, for a
Manager whose Architect named an Orchestrator as its reporting recipient, to that recorded
reporting recipient while its launch parent stays fixed—with `role_message` and keeps working.
Each parent passes it upward: Worker, Manager, Orchestrator,
Architect. You meet the question in the chat of the role agent at the top of that chain, which is
the Architect unless you started another role agent from the role launcher. A role agent without
a parent asks you in its own chat.

The Architect presents one question at a time and records your ruling. Your answer travels down
the chain with your own words in quotation marks.

The [attention bell](concepts.md#attention-bell) in the head of the dashboard's task list does not
show questions. It shows:

- a role agent that waits for a permission answer;
- a message held for a role agent;
- a task that has had no role agent in a turn for 15 minutes;
- a task that landed or was abandoned;
- drift in a code repository, and a blocked start of a worktree.

You answer a question and a permission prompt in the chat of the role agent; an entry of the bell
leads to that chat. When a role agent waits at a permission prompt, each role agent above it
passes a notice upward. The role agent at the top tells you which chat to open and names every
waiting role agent by role, task and agent id.

## When a turn ends

The host's plug-in tells a parent that a turn of one of its role agents has ended only when the
end concerns the parent. The parent receives one line when:

- a Worker, a Consolidator, a Reviewer or a Curator ends a third or later turn in a row without
  a hand-off, as [A turn that ends without a hand-off](#a-turn-that-ends-without-a-hand-off)
  describes;
- any other role agent, which the plug-in never sends back to its work, completes a turn
  without a hand-off;
- the turn did not complete (it failed or was cancelled), or its last line starts
  `IDENTITY MISMATCH:`;
- the plug-in stops checking a [declared wait](#declared-waits), or the role agent declares a
  wait on an agent it has sent nothing;
- the plug-in cannot read the host's state of the role agent, and the turn holds no hand-off.

The line names the role agent, its task, the last line of the role agent's own text shortened to
300 characters, and the place of its newest report:

```text
turn ended: <role> <agent id> · <task>; last line: <text>; newest report: <path>
```

Every other end gives the parent no line: a hand-off to anyone, a reply to a sender that waits for
it, an end while a helper of the role agent runs or one of its own role agents is in a turn, a
closed or archived role agent, and a permission prompt. A turn that delivered a `role_message` to the parent gives no line either. A role agent
that has finished its work or meets a problem tells its parent with `role_message`. The plug-in
keeps a row for every turn end in its own log, `turn-ends.jsonl`
([runtime layout](reference/runtime-layout.md)); the row of an end that gave the parent no line
says `"parentLine": "none"`. A parent that is in a turn receives the line when it is free. When
the parent of a Worker, a Consolidator, a Reviewer or a Curator is archived, the line goes to the
current Manager of the task's master.

### A turn that ends without a hand-off

A [hand-off](concepts.md#hand-off) is a delivered `role_message` or a write to a task document.
When a Worker, a Consolidator, a Reviewer or a Curator completes a turn without a hand-off, the
parent hears nothing at first:

1. The plug-in waits 60 seconds. A new turn of the role agent inside that time cancels the wait.
2. The plug-in sends the role agent a message that begins
   `[ar-plugin] turn ended with no hand-off:`. The message asks it to go on with its stage or to
   send its parent what blocks it.
3. The plug-in sends at most two such messages in a row. From the third such end on, the parent
   receives the turn-end line, marked `silent end <n> in a row`.

The plug-in sends no such message to an Architect, an Orchestrator or a Manager. It sends none
to a role agent whose own helper still runs, and none to a role agent that a provider limit
stops. It messages such a role agent once, 60 seconds after the end of the limit that the model
provider reports. When a turn ends with a last line starting `IDENTITY MISMATCH:`, the plug-in
skips the 60-second wait, sends no wake messages, and delivers the unmarked line immediately to
the parent (cut at 300 characters).

### Declared waits

A role agent that ends its turn to wait says so in the last message of the turn:

- A line that starts `WAITING FOR SUBAGENTS:` declares a wait for helpers of its harness.
- A line that starts `WAITING FOR BACKGROUND:` declares a wait for a process that the role agent
  started.
- A line that starts `WAITING FOR <agent>:`, where `<agent>` is a role or an agent ID, declares a
  wait on another agent's answer. The role agent sends its request to that agent with
  `role_message` first. `WAITING FOR developer:` declares a wait on an answer from the developer.

Such an end is not an end without a hand-off, and the parent receives no line for it.

For a helper or background wait, the plug-in asks the role agent for progress three minutes later,
or after the minutes that the line names with `check in <N> minutes`, from 1 to 30. The check
begins `[ar-plugin] subagent wait:` or `[ar-plugin] background wait:`. A role agent that answers
the check by declaring the wait again is checked again, at most three times in a row. After the
third check, the plug-in sends the role agent nothing more and gives the parent one line that says
the wait was checked three times. The count starts again after a hand-off, a message from another
agent, or an end without a declaration.

For a wait on another agent, the plug-in sends no check: the role agent continues when its next
message arrives. A message from the awaited agent ends the wait on that agent, and a new wait on it
needs a new request. When the role agent has sent the named agent nothing in the open wait, the
parent receives one line that says so. No such line goes out for a wait on the role agent's own
child or on the developer. A role name means that role's agents on the role agent's task;
`manager` means the parent, or the current Manager when the parent is archived or missing.

While the wait is open, the dashboard shows the task with the status `waiting for subagents`,
`waiting for background` or `waiting for <agent>`.

## Close a role agent

- Use [`retire_child`](tool-details.md#retire_child) to close any other role agent within the caller's
  scope. Open child seats must be retired first. Scope, active-turn (`agent-in-turn`), and
  open-children refusals append a
  `See skill://agents-remember/skills/l-01-agent-lifecycles/reference/coordination/shared/seat-recovery.md#retire-child-scope-and-active-turns.`
  pointer to `detail`.
- A message to an archived role agent is refused with `recipient-archived` and appends a
  `See skill://agents-remember/skills/l-01-agent-lifecycles/reference/message-handover.md#find-filed-messages-and-receipts.`
  pointer to `nextAction`.
- No call stops the seat server of a role agent. It ends by itself when it has been idle for 30
  seconds, as [Seat server](concepts.md#seat-server) describes.
- When a leaf is finalized, cleaned up or abandoned, the product archives its leaf role agents.
- When the developer archives a Paseo-hosted agent in Paseo, AR records its retirement on the next
  host-state refresh. The AR dashboard offers "Revive" for closed Paseo-hosted role agents (see
  [Dashboard](dashboard.md)). Native guided-pipeline Curator executions have no Paseo chat, cannot
  be revived on Paseo (revive is refused), and are retired or replaced through `retire_child` or an
  explicit replacement (`replaces_agent_id` in `role_start`, or `replacesAgentId` in launcher
  requests).
