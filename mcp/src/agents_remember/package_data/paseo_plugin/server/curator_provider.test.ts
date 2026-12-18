/**
 * Unit tests for `curator_events.ts` and `curator_provider.ts` (`ar-curator-observer`).
 */
import assert from "node:assert";
import { appendFileSync, mkdtempSync, mkdirSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import type { ProviderEvent } from "@getpaseo/plugin/server/provider";
import {
  CURATOR_OBSERVER_PROVIDER_ID,
  PIPELINE_BINDING_SCHEMA,
  PIPELINE_JOURNAL_SCHEMA,
  extractCommittedEventIds,
  readJournalPage,
  readObserverBinding,
  resolveSafeJournalPath,
} from "./curator_events.ts";
import {
  createCuratorObserverProvider,
  type ObserverTimelineClient,
  type ObserverTimelinePage,
} from "./curator_provider.ts";

const AGENT_ID = "11111111-1111-4111-8111-111111111111";
const REQUEST_ID = "22222222-2222-4222-8222-222222222222";

function makeTempStateHome(): { root: string; stateHome: string; journalsDir: string; bindingsDir: string } {
  const root = mkdtempSync(join(tmpdir(), "ar-curator-observer-test-"));
  const stateHome = join(root, "state", "agents-remember");
  const journalsDir = join(stateHome, "pipeline-journals");
  const bindingsDir = join(journalsDir, "bindings");
  mkdirSync(bindingsDir, { recursive: true });
  return { root, stateHome, journalsDir, bindingsDir };
}

function writeBinding(
  stateHome: string,
  agentId: string,
  requestId: string,
  extra: Record<string, unknown> = {},
): string {
  const journalPath = join(stateHome, "pipeline-journals", `${agentId}_${requestId}.jsonl`);
  const bindingPath = join(stateHome, "pipeline-journals", "bindings", `${agentId}.json`);
  writeFileSync(
    bindingPath,
    JSON.stringify({
      schema: PIPELINE_BINDING_SCHEMA,
      agentId,
      requestId,
      leafId: "demo-leaf-1",
      heldStoreGeneration: 0,
      journalPath,
      receiptPath: null,
      profileName: "local-strata",
      profileModel: "qwen3-coder",
      reportPath: "/tmp/report.md",
      closed: false,
      ...extra,
    }) + "\n",
    "utf8",
  );
  return journalPath;
}

function makeEventRow(
  seq: number,
  eventId: string,
  type: string,
  payload: Record<string, unknown>,
  options: { repairRound?: number; runId?: string | null; agentId?: string; requestId?: string } = {},
): string {
  return (
    JSON.stringify({
      schema: PIPELINE_JOURNAL_SCHEMA,
      seq,
      eventId,
      timestamp: `2026-12-17T03:00:${String(seq % 60).padStart(2, "0")}Z`,
      agentId: options.agentId ?? AGENT_ID,
      requestId: options.requestId ?? REQUEST_ID,
      repairRound: options.repairRound ?? 1,
      runId: options.runId ?? null,
      type,
      payload,
    }) + "\n"
  );
}

function fakeTimelineClient(pages: readonly ObserverTimelinePage[]): {
  readonly client: ObserverTimelineClient;
  readonly calls: Array<Record<string, unknown>>;
} {
  const calls: Array<Record<string, unknown>> = [];
  let index = 0;
  const client: ObserverTimelineClient = {
    agents: {
      ref() {
        return {
          timeline: {
            async refetch(options) {
              calls.push({ ...(options ?? {}) });
              const page = pages[Math.min(index, pages.length - 1)] ?? { entries: [], hasOlder: false };
              index += 1;
              return page;
            },
          },
        };
      },
    },
  };
  return { client, calls };
}

test("curator_events enforces state-root containment, rejects symlinks, handles torn tails and corruption", () => {
  const { root, stateHome, journalsDir } = makeTempStateHome();
  try {
    assert.strictEqual(resolveSafeJournalPath(stateHome, "../escape", REQUEST_ID), null);
    assert.strictEqual(resolveSafeJournalPath(stateHome, AGENT_ID, "not-a-uuid"), null);
    assert.strictEqual(
      resolveSafeJournalPath(stateHome, AGENT_ID, REQUEST_ID, "/tmp/foreign.jsonl"),
      null,
    );

    const target = join(root, "outside.jsonl");
    writeFileSync(target, "secret\n", "utf8");
    const symlinkPath = join(journalsDir, `${AGENT_ID}_${REQUEST_ID}.jsonl`);
    symlinkSync(target, symlinkPath);
    assert.strictEqual(resolveSafeJournalPath(stateHome, AGENT_ID, REQUEST_ID, symlinkPath), null);
    rmSync(symlinkPath);

    const journalPath = writeBinding(stateHome, AGENT_ID, REQUEST_ID);
    const binding = readObserverBinding(stateHome, AGENT_ID);
    assert.ok(binding !== null);
    assert.strictEqual(binding.journalPath, journalPath);

    // Write valid rows, an internal corrupt line, another valid row, and an incomplete torn tail.
    const row1 = makeEventRow(1, "ev-1", "observer_opening", { openIntentId: "oi-1", leafId: "demo-leaf-1" });
    const corrupt = "{not-valid-json-raw-secret}\n";
    const row2 = makeEventRow(2, "ev-2", "run_started", { profileName: "local-strata", backendModel: "qwen" }, { runId: "run-1" });
    const tornPrefix = '{"schema":"ar-pipeline-chat-event/v1","seq":3';
    writeFileSync(journalPath, row1 + corrupt + row2 + tornPrefix, "utf8");

    // Read in bounded page size = 2 so pagination spans multiple pages.
    const p1 = readJournalPage(stateHome, AGENT_ID, REQUEST_ID, journalPath, { startOffset: 0, pageSize: 2 });
    assert.strictEqual(p1.events.length, 2);
    assert.strictEqual(p1.events[0].eventId, "ev-1");
    assert.strictEqual(p1.events[1].type, "journal_corruption");
    assert.strictEqual(p1.corruptionCount, 1);
    assert.strictEqual(p1.hasMore, true);
    assert.strictEqual(p1.tornTail, false);

    const p2 = readJournalPage(stateHome, AGENT_ID, REQUEST_ID, journalPath, {
      startOffset: p1.nextOffset,
      pageSize: 2,
      lastSeq: 1,
    });
    assert.strictEqual(p2.events.length, 1);
    assert.strictEqual(p2.events[0].eventId, "ev-2");
    assert.strictEqual(p2.tornTail, true);
    assert.strictEqual(p2.hasMore, false);

    // Finish writing the torn line; next read picks it up cleanly without crashing or dropping.
    const restOfRow3 =
      `,"eventId":"ev-3","timestamp":"2026-12-17T03:00:03Z","agentId":"${AGENT_ID}","requestId":"${REQUEST_ID}","repairRound":1,"runId":"run-1","type":"stage_started","payload":{"stage":"stage1_cards"}}\n`;
    appendFileSync(journalPath, restOfRow3, "utf8");
    const p3 = readJournalPage(stateHome, AGENT_ID, REQUEST_ID, journalPath, {
      startOffset: p2.nextOffset,
      pageSize: 10,
      lastSeq: 2,
    });
    assert.strictEqual(p3.events.length, 1);
    assert.strictEqual(p3.events[0].eventId, "ev-3");
    assert.strictEqual(p3.tornTail, false);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("extractCommittedEventIds reads only provider-owned items and ignores user_message text", () => {
  const ids = extractCommittedEventIds([
    { item: { type: "user_message", text: "ev-fake", messageId: "ev-user", clientMessageId: "ev-client" } },
    { item: { type: "assistant_message", text: "hi", messageId: "ev-1" } },
    { item: { type: "tool_call", callId: "ev-2", metadata: { arEventId: "ev-2-meta" } } },
  ]);
  assert.strictEqual(ids.has("ev-1"), true);
  assert.strictEqual(ids.has("ev-2"), true);
  assert.strictEqual(ids.has("ev-2-meta"), true);
  assert.strictEqual(ids.has("ev-user"), false);
  assert.strictEqual(ids.has("ev-client"), false);
  assert.strictEqual(ids.has("ev-fake"), false);
});

test("curator_provider reconciles historyPrimed partial history (0, 1, multi-page backlog, offline finish)", async () => {
  const { root, stateHome } = makeTempStateHome();
  try {
    const journalPath = writeBinding(stateHome, AGENT_ID, REQUEST_ID);
    const rows = [
      makeEventRow(1, "ev-opening", "observer_opening", { openIntentId: "oi-1", leafId: "demo-leaf-1" }),
      makeEventRow(2, "ev-run", "run_started", { profileName: "local-strata", backendModel: "qwen3" }, { runId: "run-1" }),
      makeEventRow(3, "ev-call", "call_completed", { callId: "call-0001", phase: "stage1", promptTokens: 100, completionTokens: 40, cachedTokens: 20, elapsedSeconds: 1.2 }, { runId: "run-1" }),
      makeEventRow(4, "ev-term", "run_terminal", { stopReason: "completed", computationOk: true, evidenceFlushed: true, innerSeatsArchived: true, handoffDelivered: true, finalLine: "Candidate delivered to Reviewer." }, { runId: "run-1" }),
    ];
    writeFileSync(journalPath, rows.join(""), "utf8");

    // Simulate historyPrimed reconnect where Paseo already committed 1 row (ev-opening) across paginated refetch.
    const { client, calls } = fakeTimelineClient([
      {
        entries: [{ item: { type: "assistant_message", messageId: "ev-opening", text: "opening" } }],
        hasOlder: true,
        startCursor: { epoch: "ep-1", seq: 1 },
      },
      {
        entries: [{ item: { type: "user_message", messageId: "ev-run", text: "forged" } }],
        hasOlder: false,
        startCursor: null,
      },
    ]);

    const controller = createCuratorObserverProvider({
      stateHome,
      pollIntervalMs: 0,
      initialAttachDelayMs: 5,
      journalPageSize: 2,
      timelinePageSize: 1,
    });
    assert.strictEqual(controller.registration.id, CURATOR_OBSERVER_PROVIDER_ID);
    assert.strictEqual(controller.registration.requiresConfiguration, false);
    assert.strictEqual(controller.registration.command, undefined);

    controller.attachPaseo(client);
    const conn = await controller.registration.connect({
      versions: [1],
      capabilities: [
        "prompt.message",
        "prompt.steer",
        "session.persistence",
        "session.can_stop_runtime",
        "session.metrics",
        "session.revert.both",
        "permission",
      ],
    });
    assert.deepStrictEqual(conn.capabilities, [
      "prompt.message",
      "prompt.steer",
      "session.persistence",
      "session.can_stop_runtime",
      "session.metrics",
    ]);

    const events: ProviderEvent[] = [];
    conn.onEvent((e) => events.push(e));
    await conn.send({
      type: "session.open",
      requestId: "req-open",
      sessionId: "sess-1",
      config: { cwd: "/tmp", env: { PASEO_AGENT_ID: AGENT_ID }, mcpServers: {}, settings: {}, persist: true },
      history: "replay",
    });
    controller.notifyAgentAttached(AGENT_ID, client);
    await new Promise((resolve) => setTimeout(resolve, 40));

    assert.strictEqual(calls.length, 2, "expected paginated timeline refetch across 2 pages");
    const emittedIds = events
      .filter((e): e is Extract<ProviderEvent, { type: "timeline.item" }> => e.type === "timeline.item")
      .map((e) => e.item.id);
    // ev-opening was already committed; ev-run (forged only as user_message), ev-call, and ev-term MUST be backfilled.
    assert.deepStrictEqual(emittedIds, ["ev-run", "ev-call", "ev-term"]);

    // Idle can_stop_runtime returns true after terminal finish.
    await conn.send({ type: "session.can_stop_runtime", requestId: "req-stop", sessionId: "sess-1" });
    const stopReply = events.find(
      (e): e is Extract<ProviderEvent, { type: "session.can_stop_runtime" }> => e.type === "session.can_stop_runtime",
    );
    assert.strictEqual(stopReply?.canStop, true);

    await conn.close();
    controller.stop();
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("curator_provider handles prompt.steer inline, unconditional display-only interrupt, and idle interrupt without fake canceled turn", async () => {
  const { root, stateHome } = makeTempStateHome();
  try {
    const journalPath = writeBinding(stateHome, AGENT_ID, REQUEST_ID);
    writeFileSync(
      journalPath,
      makeEventRow(1, "ev-open", "observer_opening", { openIntentId: "oi-1" }) +
        makeEventRow(2, "ev-start", "run_started", { profileName: "local-strata", backendModel: "qwen3" }, { runId: "run-1" }),
      "utf8",
    );

    const controller = createCuratorObserverProvider({
      stateHome,
      pollIntervalMs: 0,
      initialAttachDelayMs: 5,
    });
    const { client } = fakeTimelineClient([{ entries: [], hasOlder: false }]);
    controller.attachPaseo(client);
    const conn = await controller.registration.connect({
      versions: [1],
      capabilities: ["prompt.message", "prompt.steer", "session.persistence", "session.can_stop_runtime", "session.metrics"],
    });
    const events: ProviderEvent[] = [];
    conn.onEvent((e) => events.push(e));

    await conn.send({
      type: "session.open",
      requestId: "req-open",
      sessionId: "sess-2",
      config: { cwd: "/tmp", env: { PASEO_AGENT_ID: AGENT_ID }, mcpServers: {}, settings: {}, persist: true },
      history: "skip",
    });
    controller.notifyAgentAttached(AGENT_ID, client);
    await new Promise((resolve) => setTimeout(resolve, 40));

    // Active round: canStop must be false.
    await conn.send({ type: "session.can_stop_runtime", requestId: "req-stop-active", sessionId: "sess-2" });
    const stopActive = events.find(
      (e): e is Extract<ProviderEvent, { type: "session.can_stop_runtime" }> =>
        e.type === "session.can_stop_runtime" && e.requestId === "req-stop-active",
    );
    assert.strictEqual(stopActive?.canStop, false);

    // Active-turn prompt.steer returns steer on active turnId + inline read-only status assistant_message.
    const startedTurn = events.find(
      (e): e is Extract<ProviderEvent, { type: "session.turn" }> => e.type === "session.turn" && e.state === "started",
    );
    assert.ok(startedTurn !== undefined);
    await conn.send({
      type: "session.prompt",
      sessionId: "sess-2",
      prompt: {
        clientMessageId: "cm-steer-1",
        delivery: "steer",
        input: { type: "message", content: [{ type: "text", text: "status?" }] },
      },
    });
    const steerResult = events.find(
      (e): e is Extract<ProviderEvent, { type: "session.prompt_result" }> =>
        e.type === "session.prompt_result" && e.clientMessageId === "cm-steer-1",
    );
    assert.deepStrictEqual(steerResult?.result, { type: "steer", turnId: startedTurn.turnId });
    const steerReply = events.find(
      (e): e is Extract<ProviderEvent, { type: "timeline.item" }> =>
        e.type === "timeline.item" && e.item.id === "ar-readonly-reply-cm-steer-1",
    );
    assert.ok(steerReply && steerReply.item.type === "assistant_message");
    assert.match(steerReply.item.text, /read-only observer/i);
    assert.match(steerReply.item.text, /role_message/i);

    // Active-turn interrupt cancels ONLY the display turn, acknowledges request, emits notice, and resumes live display.
    await conn.send({ type: "session.interrupt", requestId: "req-int-1", sessionId: "sess-2" });
    const canceledTurn = events.find(
      (e): e is Extract<ProviderEvent, { type: "session.turn" }> =>
        e.type === "session.turn" && e.turnId === startedTurn.turnId && e.state === "canceled",
    );
    assert.ok(canceledTurn !== undefined);
    const intDone = events.find(
      (e): e is Extract<ProviderEvent, { type: "request.completed" }> =>
        e.type === "request.completed" && e.requestId === "req-int-1",
    );
    assert.ok(intDone !== undefined);
    const resumedTurn = events.filter(
      (e): e is Extract<ProviderEvent, { type: "session.turn" }> => e.type === "session.turn" && e.state === "started",
    );
    assert.strictEqual(resumedTurn.length, 2, "expected fresh display turn after interrupt while run is active");

    // Append terminal row -> settles display turn cleanly, then idle interrupt emits request.completed ONLY (no fake canceled turn).
    appendFileSync(
      journalPath,
      makeEventRow(3, "ev-end", "run_terminal", { stopReason: "completed", finalLine: "Done." }, { runId: "run-1" }),
      "utf8",
    );
    controller.notifyAgentAttached(AGENT_ID, client);
    await new Promise((resolve) => setTimeout(resolve, 40));

    const canceledBeforeIdle = events.filter(
      (e) => e.type === "session.turn" && e.state === "canceled",
    ).length;
    await conn.send({ type: "session.interrupt", requestId: "req-int-idle", sessionId: "sess-2" });
    const idleDone = events.find(
      (e): e is Extract<ProviderEvent, { type: "request.completed" }> =>
        e.type === "request.completed" && e.requestId === "req-int-idle",
    );
    assert.ok(idleDone !== undefined);
    const canceledAfterIdle = events.filter(
      (e) => e.type === "session.turn" && e.state === "canceled",
    ).length;
    assert.strictEqual(canceledAfterIdle, canceledBeforeIdle, "idle interrupt must not invent a canceled turn");

    await conn.close();
    controller.stop();
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("curator_provider unbound manual open refuses journal attachment and emits advisory read-only notice", async () => {
  const { root, stateHome } = makeTempStateHome();
  try {
    const controller = createCuratorObserverProvider({ stateHome, pollIntervalMs: 0, initialAttachDelayMs: 5 });
    const conn = await controller.registration.connect({
      versions: [1],
      capabilities: ["prompt.message", "prompt.steer", "session.persistence", "session.can_stop_runtime", "session.metrics"],
    });
    const events: ProviderEvent[] = [];
    conn.onEvent((e) => events.push(e));
    await conn.send({
      type: "session.open",
      requestId: "req-unbound",
      sessionId: "sess-unbound",
      config: { cwd: "/tmp", env: {}, mcpServers: {}, settings: {}, persist: true },
      history: "skip",
    });
    await new Promise((resolve) => setTimeout(resolve, 30));
    const notice = events.find(
      (e): e is Extract<ProviderEvent, { type: "timeline.item" }> =>
        e.type === "timeline.item" && e.item.type === "assistant_message",
    );
    assert.ok(notice && notice.item.type === "assistant_message");
    assert.match(notice.item.text, /not bound/i);
    await conn.close();
    controller.stop();
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("curator_provider defers history:replay until paseoClient attaches, avoids overlapping turns on delivery:auto, and gates receipt synthesis on !hasMore", async () => {
  const { root, stateHome } = makeTempStateHome();
  const controllers: Array<{ stop(): void }> = [];
  try {
    // 1) history:replay before paseoClient attaches must NOT emit duplicates from offset 0.
    const receiptPath = join(root, "receipt.json");
    writeFileSync(
      receiptPath,
      JSON.stringify({
        agentId: AGENT_ID,
        requestId: REQUEST_ID,
        status: "completed",
        stopReason: "completed",
        repairRound: 1,
        detail: "Done.",
      }),
      "utf8",
    );
    const journalPath = writeBinding(stateHome, AGENT_ID, REQUEST_ID, { receiptPath });
    writeFileSync(
      journalPath,
      makeEventRow(1, "ev-open", "observer_opening", { openIntentId: "oi-1" }) +
        makeEventRow(2, "ev-start", "run_started", { profileName: "local-strata" }, { runId: "run-1" }),
      "utf8",
    );

    const controller = createCuratorObserverProvider({
      stateHome,
      pollIntervalMs: 0,
      initialAttachDelayMs: 5,
    });
    controllers.push(controller);
    const conn = await controller.registration.connect({
      versions: [1],
      capabilities: ["prompt.message", "prompt.steer", "session.persistence", "session.can_stop_runtime", "session.metrics"],
    });
    const events: ProviderEvent[] = [];
    conn.onEvent((e) => events.push(e));

    await conn.send({
      type: "session.open",
      requestId: "req-replay",
      sessionId: "sess-replay",
      config: { cwd: "/tmp", env: { PASEO_AGENT_ID: AGENT_ID }, mcpServers: {}, settings: {}, persist: true },
      history: "replay",
    });
    await new Promise((resolve) => setTimeout(resolve, 35));
    // Nothing emitted yet while paseoClient is unattached.
    assert.strictEqual(
      events.filter((e) => e.type === "timeline.item").length,
      0,
      "history:replay must defer offset-0 drain until paseoClient attaches",
    );

    const { client } = fakeTimelineClient([
      { entries: [{ item: { type: "assistant_message", messageId: "ev-open", text: "opening" } }], hasOlder: false },
    ]);
    controller.attachPaseo(client);
    await new Promise((resolve) => setTimeout(resolve, 35));

    const emittedIds = events
      .filter((e): e is Extract<ProviderEvent, { type: "timeline.item" }> => e.type === "timeline.item")
      .map((e) => e.item.id);
    assert.strictEqual(emittedIds.includes("ev-open"), false, "already-committed ev-open must not duplicate");
    assert.strictEqual(emittedIds.includes("ev-start"), true, "uncommitted ev-start must backfill");

    // 2) delivery:auto during an active display turn steers onto the active turn without starting an overlapping turn.
    const activeReceiptPath = join(root, "receipt-running.json");
    const agent2 = "33333333-3333-4333-8333-333333333333";
    const req2 = "44444444-4444-4444-8444-444444444444";
    writeFileSync(
      activeReceiptPath,
      JSON.stringify({ agentId: agent2, requestId: req2, status: "running", repairRound: 1 }),
      "utf8",
    );
    const journal2 = writeBinding(stateHome, agent2, req2, { receiptPath: activeReceiptPath });
    writeFileSync(
      journal2,
      makeEventRow(1, "ev-a1", "run_started", { profileName: "local-strata" }, { agentId: agent2, requestId: req2, runId: "r-2" }),
      "utf8",
    );
    const ev2: ProviderEvent[] = [];
    const unsub = conn.onEvent((e) => {
      if ("sessionId" in e && e.sessionId === "sess-auto") ev2.push(e);
    });
    await conn.send({
      type: "session.open",
      requestId: "req-auto",
      sessionId: "sess-auto",
      config: { cwd: "/tmp", env: { PASEO_AGENT_ID: agent2 }, mcpServers: {}, settings: {}, persist: true },
      history: "skip",
    });
    controller.notifyAgentAttached(agent2, client);
    await new Promise((resolve) => setTimeout(resolve, 35));

    const activeTurn = ev2.find(
      (e): e is Extract<ProviderEvent, { type: "session.turn" }> => e.type === "session.turn" && e.state === "started",
    );
    assert.ok(activeTurn !== undefined);
    await conn.send({
      type: "session.prompt",
      sessionId: "sess-auto",
      prompt: {
        clientMessageId: "cm-auto-active",
        delivery: "auto",
        input: { type: "message", content: [{ type: "text", text: "status?" }] },
      },
    });
    const autoResult = ev2.find(
      (e): e is Extract<ProviderEvent, { type: "session.prompt_result" }> =>
        e.type === "session.prompt_result" && e.clientMessageId === "cm-auto-active",
    );
    assert.deepStrictEqual(autoResult?.result, { type: "steer", turnId: activeTurn.turnId });
    const startedTurns = ev2.filter((e) => e.type === "session.turn" && e.state === "started");
    assert.strictEqual(startedTurns.length, 1, "delivery:auto during active turn must not open an overlapping turn");
    unsub();

    // 3) Receipt terminal synthesis waits until all journal pages drain (!hasMore).
    const agent3 = "55555555-5555-4555-8555-555555555555";
    const req3 = "66666666-6666-4666-8666-666666666666";
    const doneReceiptPath = join(root, "receipt-done.json");
    writeFileSync(
      doneReceiptPath,
      JSON.stringify({
        agentId: agent3,
        requestId: req3,
        status: "completed",
        stopReason: "completed",
        repairRound: 1,
        detail: "Receipt done.",
      }),
      "utf8",
    );
    const journal3 = writeBinding(stateHome, agent3, req3, { receiptPath: doneReceiptPath });
    const manyRows: string[] = [];
    for (let i = 1; i <= 260; i += 1) {
      manyRows.push(
        makeEventRow(i, `ev-page-${i}`, "stage_started", { stage: `s-${i}` }, { agentId: agent3, requestId: req3, runId: "r-3" }),
      );
    }
    writeFileSync(journal3, manyRows.join(""), "utf8");
    const pagedController = createCuratorObserverProvider({
      stateHome,
      pollIntervalMs: 0,
      initialAttachDelayMs: 5,
      journalPageSize: 1,
    });
    controllers.push(pagedController);
    const pagedConn = await pagedController.registration.connect({
      versions: [1],
      capabilities: ["prompt.message", "prompt.steer", "session.persistence", "session.can_stop_runtime", "session.metrics"],
    });
    const pagedEvents: ProviderEvent[] = [];
    pagedConn.onEvent((e) => pagedEvents.push(e));
    await pagedConn.send({
      type: "session.open",
      requestId: "req-paged",
      sessionId: "sess-paged",
      config: { cwd: "/tmp", env: { PASEO_AGENT_ID: agent3 }, mcpServers: {}, settings: {}, persist: true },
      history: "skip",
    });
    await new Promise((resolve) => setTimeout(resolve, 60));
    const timelineIds = pagedEvents
      .filter((e): e is Extract<ProviderEvent, { type: "timeline.item" }> => e.type === "timeline.item")
      .map((e) => e.item.id);
    const lastPageIdx = timelineIds.indexOf("ev-page-260");
    const synthIdx = timelineIds.findIndex((id) => id.includes("receipt-terminal"));
    assert.ok(lastPageIdx >= 0, "all 260 journal rows must drain");
    assert.ok(synthIdx > lastPageIdx, "receipt terminal synthesis must only emit AFTER final journal page (!hasMore)");

    await pagedConn.close();
    await conn.close();
  } finally {
    for (const c of controllers) c.stop();
    rmSync(root, { recursive: true, force: true });
  }
});
