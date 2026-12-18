/**
 * A declared helper or background wait is checked at most three times in a row,
 * and a seat can wait on another agent with `WAITING FOR <agent>:`.
 *
 * Run: `node --experimental-strip-types --test server/agent_wait.test.ts` from the
 * plugin directory. Every case drives the pure decision with a fake clock and a
 * fake seat, so no host is needed.
 */
import assert from "node:assert/strict";
import test from "node:test";
import { DECLARED_WAIT_CHECK_LIMIT, readAgentWaitDeclarations } from "./agent_wait.ts";
import { BACKGROUND_WAIT_FIRST_LINE, BACKGROUND_WAIT_KEYWORD, type PublishedDeclaredWait } from "./background_wait.ts";
import {
  SEAT_WAKE_FIRST_LINE,
  SUBAGENT_WAIT_FIRST_LINE,
  SUBAGENT_WAIT_KEYWORD,
  createTurnEndedTracker,
  noteAgentClosed,
  noteTurnStarted,
  openDeclaredWait,
  type HostAgentState,
  type TurnEndedAgent,
  type TurnEndedFacts,
  type TurnEndedTracker,
} from "./turn_ended.ts";
import { endSeatTurn, fakeClock, hostState, makeSender, type FakeClock, type SentMessage } from "./turn_test_fakes.ts";

const NOW = "2026-11-30T09:00:00.000Z";
const LEAF = "agents-remember/master/76_leaf.json";
const REVIEWER_ID = "0b155c18-78a9-4e37-a007-7bf9ca989dba";

const WORKER: TurnEndedFacts = { role: "worker", task: LEAF, reportPath: "/reports/worker.md" };
const MANAGER: TurnEndedFacts = { role: "manager", task: "agents-remember/master/task.json", reportPath: "/reports/manager.md" };
const REVIEWER: TurnEndedFacts = { role: "reviewer", task: LEAF, reportPath: "/reports/reviewer.md" };
const RECORDS: Record<string, TurnEndedFacts> = { seat: WORKER, parent: MANAGER, [REVIEWER_ID]: REVIEWER };

const SEAT: TurnEndedAgent = { id: "seat", parentAgentId: "parent", provider: "claude" };
const PROCESS = "pytest lanes, pid 4242, log /var/tmp/run/lanes.log, ends about 09:20";
const EXTERNAL = `From manager · agents-remember/master/task.json · agent parent\ngo on`;

type Row = { kind: string; reason: string; count: number; parentLine?: string };

function tracker(rows: Row[], published?: Map<string, PublishedDeclaredWait | null>): TurnEndedTracker {
  return createTurnEndedTracker(undefined, (row) => rows.push(row as Row), {
    acpProvider: () => false,
    ...(published === undefined ? {} : { declaredWait: (agentId: string, wait) => published.set(agentId, wait) }),
  });
}

function endWith(text: string, opening = "go on", calls: readonly unknown[] = []): unknown[] {
  return [{ type: "user_message", text: opening }, ...calls, { type: "assistant_message", text }];
}

/** A `role_message` or `role_start` row as Codex keeps it, its answer accepted. */
function arCall(tool: string, input: Record<string, unknown>, answer: Record<string, unknown> = { ok: true, status: "accepted" }) {
  return {
    type: "tool_call",
    name: `agents-remember-task.${tool}`,
    status: "completed",
    detail: { type: "unknown", input, output: { content: [{ type: "text", text: JSON.stringify(answer) }] } },
  };
}

function toParent(sent: SentMessage[]): SentMessage[] {
  return sent.filter((message) => message.agentId === "parent");
}

function toSeat(sent: SentMessage[]): SentMessage[] {
  return sent.filter((message) => message.agentId === "seat");
}

function kinds(rows: Row[]): string[] {
  return rows.map((row) => row.kind);
}

const idleHost = (extra: HostAgentState[] = []) => async () => [hostState({ id: "seat" }), hostState({ id: "parent" }), ...extra];

/** Each tracker's seat timeline, grown turn by turn as the host's own grows. */
const histories = new WeakMap<TurnEndedTracker, unknown[]>();

/** One end of the seat on the fake clock: its turn opened by `opening` and appended to its timeline. */
function end(
  seatTracker: TurnEndedTracker,
  sender: ReturnType<typeof makeSender>,
  clock: FakeClock,
  text: string,
  opening: string,
  calls: readonly unknown[] = [],
  readHost = idleHost(),
) {
  return endOn(seatTracker, sender, clock, RECORDS, endWith(text, opening, calls), readHost);
}

function endOn(
  seatTracker: TurnEndedTracker,
  sender: ReturnType<typeof makeSender>,
  clock: FakeClock,
  records: Readonly<Record<string, TurnEndedFacts>>,
  turn: readonly unknown[],
  readHost = idleHost(),
) {
  const history = histories.get(seatTracker) ?? [];
  histories.set(seatTracker, history);
  history.push(...turn);
  noteTurnStarted(SEAT, seatTracker, clock.now);
  return endSeatTurn(seatTracker, sender, clock, { agent: SEAT, records, timeline: [...history], readHost });
}

/** The last message the plugin sent the seat, as the opening of its next turn. */
function lastToSeat(sender: ReturnType<typeof makeSender>): string {
  const sent = toSeat(sender.sent);
  return sent[sent.length - 1].text;
}

for (const [label, declaration, firstLine] of [
  ["background", `${BACKGROUND_WAIT_KEYWORD} ${PROCESS}`, BACKGROUND_WAIT_FIRST_LINE],
  ["helper", `${SUBAGENT_WAIT_KEYWORD} helper A runs the lanes`, SUBAGENT_WAIT_FIRST_LINE],
] as const) {
  test(`a re-declared ${label} wait is checked three times, then not again, and the parent gets one counted line`, async () => {
    const clock = fakeClock(NOW);
    const sender = makeSender();
    const rows: Row[] = [];
    const published = new Map<string, PublishedDeclaredWait | null>();
    const seatTracker = tracker(rows, published);

    assert.equal((await end(seatTracker, sender, clock, declaration, "go on")).kind, "declared");
    for (let check = 1; check <= DECLARED_WAIT_CHECK_LIMIT; check += 1) {
      await clock.fire();
      assert.equal(toSeat(sender.sent).length, check, `check ${check} went out`);
      assert.ok(lastToSeat(sender).startsWith(firstLine));
      await end(seatTracker, sender, clock, declaration, lastToSeat(sender));
    }
    assert.equal(seatTracker.waits.get("seat"), undefined, "the fourth declaring end arms no check");
    assert.equal(toSeat(sender.sent).length, 3, "the seat got three checks and nothing more");
    const lines = toParent(sender.sent);
    assert.equal(lines.length, 1, "the parent gets one line");
    assert.match(lines[0].text, /marked: declared wait checked 3 times in a row, no further check$/);
    const name = label === "background" ? "background" : "subagent";
    assert.equal(kinds(rows).filter((kind) => kind === `${name}-wait-check-sent`).length, 3);
    const capped = rows.filter((row) => row.kind === `${name}-wait-capped`);
    assert.equal(capped.length, 1);
    assert.equal(capped[0].reason, "checked 3 times in a row; no further check");
    assert.equal(published.get("seat")?.checkDueAt, undefined, "a capped wait has no check due");
    assert.equal(seatTracker.silentEnds.get("seat"), undefined, "no silent end is counted");
  });
}

test("the run returns to zero on an external message, a hand-off and an undeclared end", async () => {
  const declaration = `${BACKGROUND_WAIT_KEYWORD} ${PROCESS}`;
  for (const reset of ["external", "hand-off", "undeclared"] as const) {
    const clock = fakeClock(NOW);
    const sender = makeSender();
    const rows: Row[] = [];
    const seatTracker = tracker(rows);
    await end(seatTracker, sender, clock, declaration, "go on");
    for (let check = 1; check <= 2; check += 1) {
      await clock.fire();
      await end(seatTracker, sender, clock, declaration, lastToSeat(sender));
    }
    assert.equal(seatTracker.waitChecks.get("seat"), 2, `${reset}: two checks answered`);
    if (reset === "external") {
      await end(seatTracker, sender, clock, declaration, EXTERNAL);
    } else if (reset === "hand-off") {
      await clock.fire();
      await end(seatTracker, sender, clock, declaration, lastToSeat(sender), [arCall("role_message", { role: "reviewer" })]);
    } else {
      await clock.fire();
      await end(seatTracker, sender, clock, "Lanes done; going on.", lastToSeat(sender));
      await end(seatTracker, sender, clock, declaration, "go on");
    }
    assert.equal(seatTracker.waitChecks.get("seat"), undefined, `${reset}: the run is back at zero`);
    // A turn start drops the pending check without the fake clock's timer, so the tracker is read.
    assert.equal(seatTracker.waits.get("seat")?.kind, "background-check", `${reset}: the next declaring end arms a check again`);
  }
});

test("close clears the run of answered checks", async () => {
  const clock = fakeClock(NOW);
  const sender = makeSender();
  const seatTracker = tracker([]);
  await end(seatTracker, sender, clock, `${BACKGROUND_WAIT_KEYWORD} ${PROCESS}`, "go on");
  await clock.fire();
  await end(seatTracker, sender, clock, `${BACKGROUND_WAIT_KEYWORD} ${PROCESS}`, lastToSeat(sender));
  assert.equal(seatTracker.waitChecks.get("seat"), 1);
  noteAgentClosed("seat", seatTracker, clock.now);
  assert.equal(seatTracker.waitChecks.get("seat"), undefined);
});

test("a wait on the Manager after its request is not checked, shows as waiting and wakes on its message", async () => {
  const clock = fakeClock(NOW);
  const sender = makeSender();
  const rows: Row[] = [];
  const published = new Map<string, PublishedDeclaredWait | null>();
  const seatTracker = tracker(rows, published);
  const request = arCall("role_message", { role: "manager", text: "go for the freeze?" }, { ok: true, status: "accepted", recipientAgentId: "parent" });

  const outcome = await end(seatTracker, sender, clock, "WAITING FOR manager: the go for the freeze", "go on", [request]);
  assert.equal(outcome.kind, "declared");
  assert.equal(clock.pending().length, 0, "no check is armed");
  assert.deepEqual(sender.sent, [], "the seat gets nothing; the request was the return to the parent, so no line");
  assert.deepEqual(published.get("seat"), {
    waitsFor: ["agent"],
    since: NOW,
    awaits: [{ agent: "manager", detail: "the go for the freeze" }],
  });
  // L77-R3: the request is a hand-off, so the end writes its row saying no
  // parent line was sent.
  assert.deepEqual(kinds(rows), ["agent-wait-declared", "left-alone"]);
  assert.equal(rows[0].reason, "declared a wait on manager (asked): the go for the freeze; no check");
  assert.deepEqual([rows[1].reason, rows[1].parentLine], ["hand-off", "none"]);
  assert.equal(seatTracker.silentEnds.get("seat"), undefined, "no silent end is counted");

  // The Manager's message wakes the seat; its next end without a declaration ends the wait.
  await end(seatTracker, sender, clock, "Freezing now.", EXTERNAL);
  assert.equal(published.get("seat"), null, "the wait has ended");
  assert.deepEqual(kinds(rows).slice(2), ["agent-wait-ended"]);
});

test("a wait on an agent asked nothing gives the parent one line per open wait", async () => {
  const clock = fakeClock(NOW);
  const sender = makeSender();
  const rows: Row[] = [];
  const seatTracker = tracker(rows);

  await end(seatTracker, sender, clock, "WAITING FOR reviewer: the round-2 verdict", "go on");
  const lines = toParent(sender.sent);
  assert.equal(lines.length, 1);
  assert.match(lines[0].text, /^turn ended: worker seat · /);
  assert.match(lines[0].text, /marked: waits on reviewer and has sent it nothing$/);
  assert.equal(rows.find((row) => row.kind === "agent-wait-unrequested")?.reason, "asked nothing of reviewer");

  await end(seatTracker, sender, clock, "WAITING FOR reviewer: the round-2 verdict", EXTERNAL);
  assert.equal(toParent(sender.sent).length, 1, "the open wait gave its line once");
  assert.equal(toSeat(sender.sent).length, 0, "the seat is never checked");
});

test("one request covers the whole open wait, a role_start too", async () => {
  for (const request of [
    arCall("role_message", { agent_id: REVIEWER_ID, text: "please review" }),
    arCall("role_start", { role: "reviewer" }, { ok: true, agentId: REVIEWER_ID }),
  ]) {
    const clock = fakeClock(NOW);
    const sender = makeSender();
    const seatTracker = tracker([]);
    await end(seatTracker, sender, clock, `WAITING FOR ${REVIEWER_ID}: the verdict`, "go on", [request]);
    await end(seatTracker, sender, clock, `WAITING FOR ${REVIEWER_ID}: the verdict`, EXTERNAL);
    const unrequested = toParent(sender.sent).filter((message) => message.text.includes("has sent it nothing"));
    assert.equal(unrequested.length, 0, "the earlier request still covers the open wait");
  }
});

test("a message from the awaited agent ends the wait on it, and a re-wait needs a new request", async () => {
  const clock = fakeClock(NOW);
  const sender = makeSender();
  const rows: Row[] = [];
  const seatTracker = tracker(rows);
  const request = arCall("role_message", { role: "manager" }, { ok: true, status: "accepted", recipientAgentId: "parent" });
  const unrequested = () => toParent(sender.sent).filter((message) => message.text.includes("has sent it nothing"));

  await end(seatTracker, sender, clock, "WAITING FOR manager: the go", "go on", [request]);
  assert.equal(unrequested().length, 0, "asked, so no line");

  // The Manager's reply ends the wait on it; the seat waits on it again without asking.
  await end(seatTracker, sender, clock, "WAITING FOR manager: the second go", EXTERNAL);
  const ended = rows.find((row) => row.kind === "agent-wait-ended");
  assert.equal(ended?.reason, "a message from manager ended the wait on it");
  assert.equal(unrequested().length, 1, "the re-wait is a new wait and its earlier request does not cover it");

  // Within that new wait the line is not repeated.
  await end(seatTracker, sender, clock, "WAITING FOR manager: the second go", "go on");
  assert.equal(unrequested().length, 1, "at most once per open wait");

  // The Manager answers again; this time the seat asks before it waits again: no line.
  await end(seatTracker, sender, clock, "WAITING FOR manager: the third go", EXTERNAL, [request]);
  assert.equal(unrequested().length, 1, "a re-wait with a new request gives none");

  // A message from another agent does not end the wait on the Manager.
  const fromReviewer = `From reviewer · ${LEAF} · agent ${REVIEWER_ID}\nverdict`;
  const before = rows.filter((row) => row.kind === "agent-wait-ended").length;
  await end(seatTracker, sender, clock, "WAITING FOR manager: the third go", fromReviewer);
  assert.equal(rows.filter((row) => row.kind === "agent-wait-ended").length, before);
  assert.equal(unrequested().length, 1);
});

test("a re-wait on the seat's own child or on the developer needs no new request", async () => {
  const childHost = idleHost([hostState({ id: "child", parentAgentId: "seat" })]);
  const records = { ...RECORDS, child: { role: "curator", task: "agents-remember/master/other.json", reportPath: "/r.md" } };
  const clock = fakeClock(NOW);
  const sender = makeSender();
  const rows: Row[] = [];
  const seatTracker = tracker(rows);
  const waits = "WAITING FOR curator: its list\nWAITING FOR developer: the ruling";
  await endOn(seatTracker, sender, clock, records, endWith(waits, "go on"), childHost);
  const fromChild = `From curator · agents-remember/master/other.json · agent child\nhalf the list`;
  await endOn(seatTracker, sender, clock, records, endWith(waits, fromChild), childHost);
  assert.equal(rows.find((row) => row.kind === "agent-wait-ended")?.reason, "a message from curator ended the wait on it");
  assert.equal(toParent(sender.sent).length, 0, "a child and the developer owe no line, in a new wait as in the first");
});

test("no line for the seat's own child or for the developer; a name with no agent says so", async () => {
  const childHost = idleHost([hostState({ id: "child", parentAgentId: "seat" })]);
  const records = { ...RECORDS, child: { role: "curator", task: "agents-remember/master/other.json", reportPath: "/r.md" } };
  const clock = fakeClock(NOW);
  const sender = makeSender();
  const seatTracker = tracker([]);
  await endOn(seatTracker, sender, clock, records, endWith("WAITING FOR curator: its list\nWAITING FOR developer: the ruling", "go on"), childHost);
  assert.equal(toParent(sender.sent).length, 0, "a child and the developer owe no line");

  const lonely = tracker([]);
  await end(lonely, sender, clock, "WAITING FOR consolidator: the merge", "go on");
  const lines = toParent(sender.sent);
  assert.equal(lines.length, 1);
  assert.match(lines[0].text, /waits on consolidator \(no such agent on its task\) and has sent it nothing$/);
});

test("a combined wait keeps its checks, capped, and the agent wait stays open", async () => {
  const clock = fakeClock(NOW);
  const sender = makeSender();
  const rows: Row[] = [];
  const published = new Map<string, PublishedDeclaredWait | null>();
  const seatTracker = tracker(rows, published);
  const request = arCall("role_message", { role: "manager" }, { ok: true, status: "accepted", recipientAgentId: "parent" });
  const both = `${BACKGROUND_WAIT_KEYWORD} ${PROCESS}\nWAITING FOR manager: the go`;

  await end(seatTracker, sender, clock, both, "go on", [request]);
  assert.equal(clock.pending().length, 1, "the background wait is checked");
  for (let check = 1; check <= DECLARED_WAIT_CHECK_LIMIT; check += 1) {
    await clock.fire();
    await end(seatTracker, sender, clock, both, lastToSeat(sender));
  }
  assert.equal(clock.pending().length, 0, "capped after three checks");
  assert.deepEqual(published.get("seat")?.waitsFor, ["background", "agent"]);
  assert.equal(published.get("seat")?.checkDueAt, undefined);
  const lines = toParent(sender.sent);
  assert.equal(lines.length, 1, "one counted line, and no line for the asked Manager");
  assert.match(lines[0].text, /checked 3 times in a row/);

  // The process ended: the seat re-declares only the agent wait, which stays open with no check.
  await end(seatTracker, sender, clock, "Lanes passed.\nWAITING FOR manager: the go", "go on");
  assert.deepEqual(published.get("seat")?.waitsFor, ["agent"]);
  assert.equal(clock.pending().length, 0);
  assert.equal(seatTracker.waitChecks.get("seat"), undefined, "no checked wait is left, so the run is at zero");
  assert.ok(kinds(rows).includes("background-wait-ended"));
  assert.equal(toParent(sender.sent).length, 1, "the asked Manager still owes no line");
  assert.equal(sender.sent.filter((message) => message.text.startsWith(SEAT_WAKE_FIRST_LINE)).length, 0);
});

test("a declaration names a role or an agent id; SUBAGENTS, BACKGROUND and other words are none", () => {
  assert.deepEqual(
    readAgentWaitDeclarations(
      [
        "**WAITING FOR Manager:** the go",
        `- WAITING FOR ${REVIEWER_ID.toUpperCase()}: verdict`,
        "WAITING FOR SUBAGENTS: helper A",
        "WAITING FOR BACKGROUND: pid 1",
        "WAITING FOR approval: nothing",
        "I am WAITING FOR manager: mid-line is no declaration",
        "WAITING FOR manager: a second line for the same agent",
      ].join("\n"),
    ),
    [
      { agent: "manager", detail: "the go" },
      { agent: REVIEWER_ID, detail: "verdict" },
    ],
  );
  assert.deepEqual(readAgentWaitDeclarations(null), []);
});

test("ACP ID-addressed role_message to registered detached curator clears both false alerts while unrequested wait still warns", async () => {
  const curatorId = "7a8b9c0d-1111-4222-8333-444455556666";
  const reviewerSeat: TurnEndedAgent = {
    id: REVIEWER_ID,
    parentAgentId: "parent",
    provider: "antigravity-acp",
  };
  const curatorFacts: TurnEndedFacts = {
    role: "curator",
    task: LEAF,
    reportPath: `/notes/reports/role-launch/L98-curator-${curatorId}.md`,
  };
  const recordsWithCurator: Record<string, TurnEndedFacts> = {
    ...RECORDS,
    [curatorId]: curatorFacts,
  };
  // Detached curator has hostAgentExists: false, so hostState never contains curatorId.
  const detachedHost = async () => [hostState({ id: REVIEWER_ID }), hostState({ id: "parent" })];
  const openedAnswer = JSON.stringify({
    ok: true,
    status: "accepted",
    recipientAgentId: curatorId,
    taken: "started",
    openedHeldSeat: true,
  });

  // Exact Paseo 0.17.4 acp-agent.js plain_text shapes where agent_id input args are dropped:
  // (a) direct tool result text, (b) double-escaped {"result": "..."} wrapper, and (c) structured input.
  const acpRows = [
    {
      label: "acp-plain-text-direct",
      row: {
        type: "tool_call",
        callId: "tc-acp-direct",
        name: "other",
        status: "completed",
        metadata: { kind: "other", title: "mcp__agents_remember_task__role_message" },
        detail: {
          type: "plain_text",
          label: "mcp__agents_remember_task__role_message",
          text: `mcp__agents_remember_task__role_message result\n- **result:** ${openedAnswer}`,
          icon: "wrench",
        },
      },
    },
    {
      label: "acp-plain-text-escaped-wrapper",
      row: {
        type: "tool_call",
        callId: "tc-acp-wrapped",
        name: "other",
        status: "completed",
        metadata: { kind: "other", title: "tool_call: Agents Remember Task · role message" },
        detail: {
          type: "plain_text",
          label: "tool_call: Agents Remember Task · role message",
          text: JSON.stringify({ result: openedAnswer }),
          icon: "wrench",
        },
      },
    },
    {
      label: "structured-agent-id-input",
      row: arCall(
        "role_message",
        { agent_id: curatorId, text: "Code PASS; please curate." },
        { ok: true, status: "accepted", recipientAgentId: curatorId, taken: "started" },
      ),
    },
  ];

  for (const { label, row } of acpRows) {
    const clock = fakeClock(NOW);
    const sender = makeSender();
    const rows: Row[] = [];
    const seatTracker = tracker(rows);
    noteTurnStarted(reviewerSeat, seatTracker, clock.now);
    await endSeatTurn(seatTracker, sender, clock, {
      agent: reviewerSeat,
      records: recordsWithCurator,
      timeline: endWith("WAITING FOR curator: memory curation candidate", "go on", [row]),
      readHost: detachedHost,
    });
    assert.equal(toParent(sender.sent).length, 0, `${label}: both false alerts must clear`);
    assert.equal(
      rows[0].reason,
      "declared a wait on curator (asked): memory curation candidate; no check",
      `${label}: curator resolved and recognised as asked`,
    );
  }

  // Genuine unrequested wait on registered detached curator still warns without "(no such agent on its task)".
  const clockWarn = fakeClock(NOW);
  const senderWarn = makeSender();
  const trackerWarn = tracker([]);
  noteTurnStarted(reviewerSeat, trackerWarn, clockWarn.now);
  await endSeatTurn(trackerWarn, senderWarn, clockWarn, {
    agent: reviewerSeat,
    records: recordsWithCurator,
    timeline: endWith("WAITING FOR curator: memory curation candidate", "go on"),
    readHost: detachedHost,
  });
  const warnLines = toParent(senderWarn.sent);
  assert.equal(warnLines.length, 1);
  assert.match(warnLines[0].text, /marked: waits on curator and has sent it nothing$/);
  assert.doesNotMatch(warnLines[0].text, /\(no such agent on its task\)/);

  // After unpublish_role_agent removes curatorId, waiting on curator warns "(no such agent on its task)".
  const clockGone = fakeClock(NOW);
  const senderGone = makeSender();
  const trackerGone = tracker([]);
  noteTurnStarted(reviewerSeat, trackerGone, clockGone.now);
  await endSeatTurn(trackerGone, senderGone, clockGone, {
    agent: reviewerSeat,
    records: RECORDS,
    timeline: endWith("WAITING FOR curator: memory curation candidate", "go on"),
    readHost: detachedHost,
  });
  const goneLines = toParent(senderGone.sent);
  assert.equal(goneLines.length, 1);
  assert.match(
    goneLines[0].text,
    /marked: waits on curator \(no such agent on its task\) and has sent it nothing$/,
  );
});
