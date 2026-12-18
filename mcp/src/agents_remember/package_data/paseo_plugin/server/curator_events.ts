/**
 * Sanitized AR-owned journal reader, binding containment validator, and timeline
 * projector for the internal `ar-curator-observer` foreground Paseo provider.
 *
 * Reads append-only JSONL rows from `<AR_STATE_HOME>/pipeline-journals/` in
 * bounded pages with torn-tail and internal-corruption resilience, never
 * truncating or deleting archived evidence.
 */
import { closeSync, lstatSync, openSync, readFileSync, readSync } from "node:fs";
import { homedir } from "node:os";
import { isAbsolute, join, resolve } from "node:path";
import type { ProviderMetric, ProviderTimelineItem } from "@getpaseo/plugin/server/provider";

export const CURATOR_OBSERVER_PROVIDER_ID = "ar-curator-observer";
export const PIPELINE_JOURNAL_SCHEMA = "ar-pipeline-chat-event/v1";
export const PIPELINE_BINDING_SCHEMA = "ar-pipeline-observer-binding/v1";
export const PIPELINE_JOURNALS_SUBDIR = "pipeline-journals";
export const PIPELINE_BINDINGS_SUBDIR = "bindings";
export const DEFAULT_JOURNAL_PAGE_SIZE = 200;

const READ_CHUNK_BYTES = 64 * 1024;
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export interface ObserverBinding {
  readonly schema: typeof PIPELINE_BINDING_SCHEMA;
  readonly agentId: string;
  readonly requestId: string;
  readonly leafId: string;
  readonly heldStoreGeneration: number;
  readonly journalPath: string;
  readonly receiptPath: string | null;
  readonly profileName: string | null;
  readonly profileModel: string | null;
  readonly reportPath: string | null;
  readonly closed: boolean;
}

export interface CuratorJournalEvent {
  readonly schema: typeof PIPELINE_JOURNAL_SCHEMA;
  readonly seq: number;
  readonly eventId: string;
  readonly timestamp: string;
  readonly agentId: string;
  readonly requestId: string;
  readonly repairRound: number;
  readonly runId: string | null;
  readonly type: string;
  readonly payload: Readonly<Record<string, unknown>>;
}

export interface JournalPageResult {
  readonly events: readonly CuratorJournalEvent[];
  readonly nextOffset: number;
  readonly hasMore: boolean;
  readonly tornTail: boolean;
  readonly corruptionCount: number;
  readonly unreadable: boolean;
  readonly unreadableReason: string | null;
}

export interface ObserverProgressState {
  leafId: string | null;
  profileName: string | null;
  backendModel: string | null;
  reportPath: string | null;
  repairRound: number;
  runId: string | null;
  stage: string | null;
  activeRound: boolean;
  terminal: boolean;
  stopReason: string | null;
  callCount: number;
  promptTokens: number;
  completionTokens: number;
  cachedTokens: number;
  journalUnreadable: boolean;
  lastSeq: number;
}

export function isUuid(value: unknown): value is string {
  return typeof value === "string" && UUID_PATTERN.test(value);
}

/** Resolve AR's state home (`<XDG_STATE_HOME>/agents-remember` or `~/.local/state/agents-remember`). */
export function resolveArStateHome(env: NodeJS.ProcessEnv = process.env): string {
  const xdg = env["XDG_STATE_HOME"];
  if (typeof xdg === "string" && xdg.trim() !== "" && isAbsolute(xdg)) {
    return resolve(xdg, "agents-remember");
  }
  return resolve(homedir(), ".local", "state", "agents-remember");
}

export function pipelineJournalsRoot(stateHome: string): string {
  return resolve(stateHome, PIPELINE_JOURNALS_SUBDIR);
}

export function pipelineBindingsRoot(stateHome: string): string {
  return resolve(stateHome, PIPELINE_JOURNALS_SUBDIR, PIPELINE_BINDINGS_SUBDIR);
}

function isSymlinkPath(targetPath: string): boolean {
  try {
    return lstatSync(targetPath).isSymbolicLink();
  } catch (error) {
    if ((error as { code?: string }).code === "ENOENT") return false;
    return true;
  }
}

function hasPathContainment(rootDir: string, candidatePath: string): boolean {
  const normalizedRoot = resolve(rootDir);
  const normalizedCandidate = resolve(candidatePath);
  return (
    normalizedCandidate.startsWith(`${normalizedRoot}/`) ||
    normalizedCandidate === normalizedRoot
  );
}

/**
 * Validate and resolve the canonical AR-owned journal path for `(agentId, requestId)`.
 * Refuses non-UUID components, traversal, foreign roots, and symlinks.
 */
export function resolveSafeJournalPath(
  stateHome: string,
  agentId: string,
  requestId: string,
  declaredPath?: string | null,
): string | null {
  if (!isUuid(agentId) || !isUuid(requestId)) return null;
  const journalsDir = pipelineJournalsRoot(stateHome);
  if (isSymlinkPath(stateHome) || isSymlinkPath(journalsDir)) return null;
  const expected = resolve(journalsDir, `${agentId}_${requestId}.jsonl`);
  if (!hasPathContainment(journalsDir, expected)) return null;
  if (declaredPath !== undefined && declaredPath !== null && declaredPath !== "") {
    if (!isAbsolute(declaredPath) || resolve(declaredPath) !== expected) return null;
  }
  if (isSymlinkPath(expected)) return null;
  return expected;
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function optionalText(value: unknown): string | null {
  return typeof value === "string" && value.trim() !== "" ? value.trim() : null;
}

function optionalNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** Read and validate AR's binding file for `agentId` under `<AR_STATE_HOME>/pipeline-journals/bindings/`. */
export function readObserverBinding(
  stateHome: string,
  agentId: string | undefined,
): ObserverBinding | null {
  if (!isUuid(agentId)) return null;
  const journalsDir = pipelineJournalsRoot(stateHome);
  const bindingsDir = pipelineBindingsRoot(stateHome);
  if (isSymlinkPath(stateHome) || isSymlinkPath(journalsDir) || isSymlinkPath(bindingsDir)) {
    return null;
  }
  const bindingPath = resolve(bindingsDir, `${agentId}.json`);
  if (!hasPathContainment(bindingsDir, bindingPath) || isSymlinkPath(bindingPath)) {
    return null;
  }
  let raw: unknown;
  try {
    raw = JSON.parse(readFileSync(bindingPath, "utf8"));
  } catch {
    return null;
  }
  const doc = asRecord(raw);
  if (doc === null || doc["schema"] !== PIPELINE_BINDING_SCHEMA) return null;
  if (doc["agentId"] !== agentId) return null;
  const requestId = doc["requestId"];
  if (!isUuid(requestId)) return null;
  const safeJournal = resolveSafeJournalPath(
    stateHome,
    agentId,
    requestId,
    typeof doc["journalPath"] === "string" ? doc["journalPath"] : null,
  );
  if (safeJournal === null) return null;
  const generation =
    typeof doc["heldStoreGeneration"] === "number" && Number.isInteger(doc["heldStoreGeneration"])
      ? doc["heldStoreGeneration"]
      : 0;
  return {
    schema: PIPELINE_BINDING_SCHEMA,
    agentId,
    requestId,
    leafId: optionalText(doc["leafId"]) ?? "unknown",
    heldStoreGeneration: generation,
    journalPath: safeJournal,
    receiptPath: optionalText(doc["receiptPath"]),
    profileName: optionalText(doc["profileName"]),
    profileModel: optionalText(doc["profileModel"]),
    reportPath: optionalText(doc["reportPath"]),
    closed: doc["closed"] === true,
  };
}

function parseJournalLine(
  lineText: string,
  lineOffset: number,
  expectedAgentId: string,
  expectedRequestId: string,
  fallbackSeq: number,
): { event: CuratorJournalEvent; corrupt: boolean } | null {
  if (lineText.trim() === "") return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(lineText);
  } catch {
    return {
      corrupt: true,
      event: makeCorruptionEvent(lineOffset, expectedAgentId, expectedRequestId, fallbackSeq, "malformed JSON"),
    };
  }
  const doc = asRecord(parsed);
  if (doc === null) {
    return {
      corrupt: true,
      event: makeCorruptionEvent(lineOffset, expectedAgentId, expectedRequestId, fallbackSeq, "non-object row"),
    };
  }
  const seq = doc["seq"];
  const eventId = optionalText(doc["eventId"]);
  const type = optionalText(doc["type"]);
  const agentId = doc["agentId"];
  const requestId = doc["requestId"];
  if (
    doc["schema"] !== PIPELINE_JOURNAL_SCHEMA ||
    typeof seq !== "number" ||
    !Number.isInteger(seq) ||
    seq <= 0 ||
    eventId === null ||
    type === null ||
    agentId !== expectedAgentId ||
    requestId !== expectedRequestId
  ) {
    return {
      corrupt: true,
      event: makeCorruptionEvent(
        lineOffset,
        expectedAgentId,
        expectedRequestId,
        fallbackSeq,
        "schema or identity mismatch",
      ),
    };
  }
  const repairRound =
    typeof doc["repairRound"] === "number" && Number.isInteger(doc["repairRound"]) && doc["repairRound"] >= 1
      ? doc["repairRound"]
      : 1;
  const payload = asRecord(doc["payload"]) ?? {};
  return {
    corrupt: false,
    event: {
      schema: PIPELINE_JOURNAL_SCHEMA,
      seq,
      eventId,
      timestamp: optionalText(doc["timestamp"]) ?? new Date().toISOString(),
      agentId,
      requestId,
      repairRound,
      runId: optionalText(doc["runId"]),
      type,
      payload,
    },
  };
}

function makeCorruptionEvent(
  lineOffset: number,
  agentId: string,
  requestId: string,
  seq: number,
  reason: string,
): CuratorJournalEvent {
  return {
    schema: PIPELINE_JOURNAL_SCHEMA,
    seq,
    eventId: `ar-corrupt-${requestId.slice(0, 8)}-off-${lineOffset}`,
    timestamp: new Date().toISOString(),
    agentId,
    requestId,
    repairRound: 1,
    runId: null,
    type: "journal_corruption",
    payload: { offset: lineOffset, reason },
  };
}

/**
 * Read one bounded page of newline-terminated events from `journalPath` starting at `startOffset`.
 * Leaves an incomplete trailing line unread (`tornTail: true`) without crashing, flags internal
 * line corruption explicitly, and never truncates or deletes journal bytes.
 */
export function readJournalPage(
  stateHome: string,
  agentId: string,
  requestId: string,
  journalPath: string,
  options: { readonly startOffset?: number; readonly pageSize?: number; readonly lastSeq?: number } = {},
): JournalPageResult {
  const safePath = resolveSafeJournalPath(stateHome, agentId, requestId, journalPath);
  if (safePath === null) {
    return {
      events: [],
      nextOffset: options.startOffset ?? 0,
      hasMore: false,
      tornTail: false,
      corruptionCount: 0,
      unreadable: true,
      unreadableReason: "journal path failed AR state-root containment or symlink check",
    };
  }
  const startOffset = Math.max(0, options.startOffset ?? 0);
  const pageSize = Math.max(1, options.pageSize ?? DEFAULT_JOURNAL_PAGE_SIZE);
  let fd: number;
  let fileSize: number;
  try {
    const stat = lstatSync(safePath);
    if (stat.isSymbolicLink() || !stat.isFile()) {
      return {
        events: [],
        nextOffset: startOffset,
        hasMore: false,
        tornTail: false,
        corruptionCount: 0,
        unreadable: true,
        unreadableReason: "journal path is not a regular non-symlink file",
      };
    }
    fileSize = stat.size;
    fd = openSync(safePath, "r");
  } catch (error) {
    const code = (error as { code?: string }).code;
    if (code === "ENOENT") {
      return {
        events: [],
        nextOffset: startOffset,
        hasMore: false,
        tornTail: false,
        corruptionCount: 0,
        unreadable: false,
        unreadableReason: null,
      };
    }
    return {
      events: [],
      nextOffset: startOffset,
      hasMore: false,
      tornTail: false,
      corruptionCount: 0,
      unreadable: true,
      unreadableReason: error instanceof Error ? error.message : String(error),
    };
  }

  const events: CuratorJournalEvent[] = [];
  let offset = startOffset;
  let lastSeq = options.lastSeq ?? 0;
  let corruptionCount = 0;
  let tornTail = false;
  let pendingBytes = Buffer.alloc(0);
  let pendingStartOffset = startOffset;
  const chunk = Buffer.allocUnsafe(READ_CHUNK_BYTES);

  try {
    while (events.length < pageSize && offset < fileSize) {
      const toRead = Math.min(READ_CHUNK_BYTES, fileSize - offset);
      const bytesRead = readSync(fd, chunk, 0, toRead, offset);
      if (bytesRead <= 0) break;
      const slice = chunk.subarray(0, bytesRead);
      const combined = pendingBytes.length > 0 ? Buffer.concat([pendingBytes, slice]) : slice;
      let cursor = 0;
      while (events.length < pageSize) {
        const nl = combined.indexOf(0x0a, cursor);
        if (nl === -1) break;
        const lineBuf = combined.subarray(cursor, nl);
        const lineStart = pendingStartOffset + cursor;
        cursor = nl + 1;
        const lineText = lineBuf.toString("utf8").replace(/\r$/, "");
        const parsed = parseJournalLine(lineText, lineStart, agentId, requestId, lastSeq);
        if (parsed !== null) {
          if (parsed.corrupt) corruptionCount += 1;
          else lastSeq = Math.max(lastSeq, parsed.event.seq);
          events.push(parsed.event);
        }
      }
      if (events.length >= pageSize) {
        offset = pendingStartOffset + cursor;
        pendingBytes = Buffer.alloc(0);
        pendingStartOffset = offset;
        break;
      }
      pendingBytes = Buffer.from(combined.subarray(cursor));
      pendingStartOffset = pendingStartOffset + cursor;
      offset += bytesRead;
    }
    if (pendingBytes.length > 0) {
      tornTail = true;
      offset = pendingStartOffset;
    }
  } catch (error) {
    return {
      events,
      nextOffset: offset,
      hasMore: false,
      tornTail,
      corruptionCount,
      unreadable: true,
      unreadableReason: error instanceof Error ? error.message : String(error),
    };
  } finally {
    closeSync(fd);
  }

  return {
    events,
    nextOffset: offset,
    hasMore: !tornTail && offset < fileSize,
    tornTail,
    corruptionCount,
    unreadable: false,
    unreadableReason: null,
  };
}

/** Create initial observer progress state seeded from an AR binding. */
export function createObserverProgressState(binding: ObserverBinding | null): ObserverProgressState {
  return {
    leafId: binding?.leafId ?? null,
    profileName: binding?.profileName ?? null,
    backendModel: binding?.profileModel ?? null,
    reportPath: binding?.reportPath ?? null,
    repairRound: 1,
    runId: null,
    stage: null,
    activeRound: false,
    terminal: false,
    stopReason: null,
    callCount: 0,
    promptTokens: 0,
    completionTokens: 0,
    cachedTokens: 0,
    journalUnreadable: false,
    lastSeq: 0,
  };
}

/** Apply one sanitized journal event to the observer's summary state. */
export function applyEventToState(state: ObserverProgressState, event: CuratorJournalEvent): void {
  state.lastSeq = Math.max(state.lastSeq, event.seq);
  state.repairRound = Math.max(state.repairRound, event.repairRound);
  if (event.runId) state.runId = event.runId;
  const p = event.payload;
  const profileName = optionalText(p["profileName"]);
  if (profileName) state.profileName = profileName;
  const backendModel = optionalText(p["backendModel"] ?? p["model"]);
  if (backendModel) state.backendModel = backendModel;
  const reportPath = optionalText(p["reportPath"]);
  if (reportPath) state.reportPath = reportPath;
  const leafId = optionalText(p["leafId"]);
  if (leafId) state.leafId = leafId;

  switch (event.type) {
    case "run_started":
    case "round_started":
      state.activeRound = true;
      state.terminal = false;
      state.stopReason = null;
      state.stage = event.type === "round_started" ? "stage3_repair" : "starting";
      break;
    case "stage_started":
      state.activeRound = true;
      state.stage = optionalText(p["stage"]) ?? state.stage;
      break;
    case "stage_completed":
      state.stage = optionalText(p["stage"]) ?? state.stage;
      break;
    case "call_started":
      state.activeRound = true;
      break;
    case "call_completed":
      state.callCount += 1;
      state.promptTokens += optionalNumber(p["promptTokens"]) ?? 0;
      state.completionTokens += optionalNumber(p["completionTokens"]) ?? 0;
      state.cachedTokens += optionalNumber(p["cachedTokens"]) ?? 0;
      break;
    case "round_finished":
      state.activeRound = false;
      state.stopReason = optionalText(p["stopReason"]) ?? state.stopReason;
      break;
    case "run_terminal":
      state.activeRound = false;
      state.terminal = true;
      state.stopReason = optionalText(p["stopReason"]) ?? state.stopReason;
      break;
    default:
      break;
  }
}

/**
 * Reconstruct a missing terminal row from the authoritative receipt when the runner exited before
 * flushing `run_terminal` to the journal.
 */
export function synthesizeReceiptTerminalEvent(
  binding: ObserverBinding,
  state: ObserverProgressState,
): CuratorJournalEvent | null {
  if (state.terminal || !binding.receiptPath || isSymlinkPath(binding.receiptPath)) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(readFileSync(binding.receiptPath, "utf8"));
  } catch {
    return null;
  }
  const receipt = asRecord(parsed);
  if (receipt === null) return null;
  if (receipt["agentId"] !== binding.agentId || receipt["requestId"] !== binding.requestId) {
    return null;
  }
  const status = optionalText(receipt["status"]);
  if (status !== "failed" && status !== "completed" && status !== "stopped") {
    return null;
  }
  const outcome = asRecord(receipt["pipelineOutcome"]);
  const receiptRound =
    typeof receipt["repairRound"] === "number" && Number.isInteger(receipt["repairRound"])
      ? receipt["repairRound"]
      : 1;
  // Never attribute an earlier round's completed/failed receipt to a newer round in progress.
  if (receiptRound < state.repairRound) return null;
  const repairRound = receiptRound;
  const stopReason =
    optionalText(outcome?.["stopReason"]) ?? optionalText(receipt["stopReason"]) ?? status;
  const reportObj = asRecord(receipt["report"]);
  const reportPath =
    optionalText(reportObj?.["canonicalPath"]) ??
    optionalText(reportObj?.["path"]) ??
    binding.reportPath;
  const summaryLine =
    status === "completed"
      ? `Completed round ${repairRound} (${stopReason}) — reconstructed from authoritative receipt.`
      : `Stopped at round ${repairRound} — ${stopReason}; reconstructed from authoritative receipt.`;
  return {
    schema: PIPELINE_JOURNAL_SCHEMA,
    seq: state.lastSeq + 1,
    eventId: `ar-receipt-terminal-${binding.requestId.slice(0, 8)}-r${repairRound}-${stopReason}`,
    timestamp: optionalText(receipt["terminalObservedAt"]) ?? optionalText(receipt["updatedAt"]) ?? new Date().toISOString(),
    agentId: binding.agentId,
    requestId: binding.requestId,
    repairRound,
    runId: state.runId,
    type: "run_terminal",
    payload: {
      status,
      stopReason,
      internalReason: optionalText(outcome?.["internalReason"]) ?? stopReason,
      computationOk: outcome?.["computationOk"] === true,
      evidenceFlushed: outcome?.["evidenceFlushed"] === true,
      innerSeatsArchived: outcome?.["innerSeatsArchived"] === true,
      handoffDelivered: outcome?.["handoffDelivered"] === true,
      reportPath,
      finalLine: summaryLine,
      reconstructedFromReceipt: true,
    },
  };
}

function formatNumber(value: unknown): string {
  return typeof value === "number" && Number.isFinite(value) ? String(value) : "0";
}

function formatDuration(seconds: unknown): string {
  if (typeof seconds !== "number" || !Number.isFinite(seconds)) return "";
  return `${seconds.toFixed(seconds < 10 ? 2 : 1)}s`;
}

function renderAssistant(eventId: string, text: string): ProviderTimelineItem {
  return {
    id: eventId,
    type: "assistant_message",
    text,
    messageId: eventId,
  };
}

function renderToolCall(
  eventId: string,
  callId: string,
  name: string,
  status: "running" | "completed" | "failed",
  label: string,
  text: string,
  icon: "sparkles" | "brain" | "eye" | "bot" | "wrench",
  errorValue?: string,
): ProviderTimelineItem {
  const base = {
    id: eventId,
    type: "tool_call" as const,
    callId,
    name,
    detail: { type: "plain_text" as const, label, text, icon },
    metadata: { arEventId: eventId, arObserverEvent: true },
  };
  if (status === "failed") {
    return { ...base, status: "failed", error: errorValue ?? "failed" };
  }
  return { ...base, status, error: null };
}

/** Convert one sanitized journal event into provider-owned timeline items carrying `event.eventId`. */
export function renderJournalEvent(event: CuratorJournalEvent): readonly ProviderTimelineItem[] {
  const p = event.payload;
  switch (event.type) {
    case "observer_opening": {
      const leaf = optionalText(p["leafId"]) ?? "leaf";
      const profile = optionalText(p["profileName"]) ?? "default";
      const model = optionalText(p["backendModel"]);
      const openIntent = optionalText(p["openIntentId"]) ?? "";
      const kind = optionalText(p["kind"]) ?? "initial";
      const modelPart = model ? ` · backend model: ${model}` : "";
      const intentPart = openIntent ? ` · intent: ${openIntent}` : "";
      return [
        renderAssistant(
          event.eventId,
          `Curator pipeline observer attached (${kind}, round ${event.repairRound}) for ${leaf} · profile: ${profile}${modelPart}${intentPart}. Read-only live view.`,
        ),
      ];
    }
    case "message_received": {
      const senderRole = optionalText(p["senderRole"]) ?? "unknown";
      const senderId = optionalText(p["senderAgentId"]);
      const verdict = optionalText(p["verdict"]) ?? "recorded";
      const reason = optionalText(p["reason"]);
      const who = senderId ? `${senderRole} (${senderId})` : senderRole;
      const suffix = reason ? ` — ${reason}` : "";
      return [
        renderAssistant(
          event.eventId,
          `AR role_message from ${who}: ${verdict}${suffix}`,
        ),
      ];
    }
    case "run_started":
    case "round_started": {
      const profile = optionalText(p["profileName"]) ?? "unknown";
      const backendModel = optionalText(p["backendModel"]) ?? "unknown";
      const findings = Array.isArray(p["findingIds"])
        ? (p["findingIds"] as unknown[]).filter((x): x is string => typeof x === "string")
        : [];
      const findingLine = findings.length > 0 ? ` · findings: ${findings.join(", ")}` : "";
      const header = event.type === "round_started" ? "Repair round started" : "Guided curation run started";
      return [
        renderAssistant(
          event.eventId,
          `${header} (round ${event.repairRound}, runId=${event.runId ?? "pending"}) · requested profile: ${profile} · backend model: ${backendModel}${findingLine}`,
        ),
      ];
    }
    case "stage_started": {
      const stage = optionalText(p["stage"]) ?? "stage";
      const itemCount = optionalNumber(p["itemCount"]);
      const countText = itemCount !== null ? ` (${itemCount} items)` : "";
      return [
        renderToolCall(
          event.eventId,
          event.eventId,
          `stage:${stage}`,
          "running",
          `Stage ${stage}${countText}`,
          `Started ${stage} (round ${event.repairRound})${countText}`,
          "sparkles",
        ),
      ];
    }
    case "stage_completed": {
      const stage = optionalText(p["stage"]) ?? "stage";
      const parts: string[] = [`Completed ${stage} (round ${event.repairRound})`];
      const dur = formatDuration(p["elapsedSeconds"]);
      if (dur) parts.push(`elapsed=${dur}`);
      const dispositions = optionalText(p["dispositions"]);
      if (dispositions) parts.push(`dispositions=${dispositions}`);
      const cards = Array.isArray(p["editedCards"])
        ? (p["editedCards"] as unknown[]).filter((x): x is string => typeof x === "string")
        : [];
      if (cards.length > 0) parts.push(`edited cards (${cards.length}): ${cards.join(", ")}`);
      const families = optionalNumber(p["familyCount"]);
      if (families !== null) parts.push(`families=${families}`);
      const dependents = optionalNumber(p["dependentCount"]);
      if (dependents !== null) parts.push(`dependents=${dependents}`);
      const ok = p["ok"] !== false;
      return [
        renderToolCall(
          event.eventId,
          event.eventId,
          `stage:${stage}`,
          ok ? "completed" : "failed",
          `Stage ${stage} ${ok ? "completed" : "failed"}`,
          parts.join(" · "),
          "sparkles",
          ok ? undefined : optionalText(p["detail"]) ?? "stage failed",
        ),
      ];
    }
    case "call_started": {
      const callId = optionalText(p["callId"]) ?? event.eventId;
      const phase = optionalText(p["phase"]) ?? "llm";
      const slice = optionalText(p["slice"]) ?? "";
      const label = slice ? `${phase} (${slice})` : phase;
      const startedAt = optionalText(p["startedAt"]) ?? event.timestamp;
      return [
        renderToolCall(
          event.eventId,
          event.eventId,
          `call:${phase}`,
          "running",
          `LLM call ${callId}: ${label}`,
          `Started ${callId} at ${startedAt} · phase=${phase}${slice ? ` · slice=${slice}` : ""}`,
          "brain",
        ),
      ];
    }
    case "call_completed": {
      const callId = optionalText(p["callId"]) ?? event.eventId;
      const phase = optionalText(p["phase"]) ?? "llm";
      const slice = optionalText(p["slice"]) ?? "";
      const ok = p["ok"] !== false;
      const dur = formatDuration(p["elapsedSeconds"]);
      const tokens = `tokens prompt=${formatNumber(p["promptTokens"])} completion=${formatNumber(p["completionTokens"])} cached=${formatNumber(p["cachedTokens"])}`;
      const details: string[] = [`${callId} ${ok ? "ok" : "failed"}`, tokens];
      if (dur) details.push(`elapsed=${dur}`);
      const retryCategory = optionalText(p["retryCategory"]);
      const retryField = optionalText(p["retryField"]);
      if (retryCategory || retryField) {
        details.push(`retry=${[retryCategory, retryField].filter(Boolean).join(":")}`);
      }
      const seatRotation = optionalText(p["seatRotation"]);
      if (seatRotation) details.push(`innerSeat=${seatRotation}`);
      const retained = optionalNumber(p["retainedTokens"]);
      const billed = optionalNumber(p["billedTokens"]);
      if (retained !== null || billed !== null) {
        details.push(`hostSeat retained=${retained ?? 0} billed=${billed ?? 0}`);
      }
      return [
        renderToolCall(
          event.eventId,
          event.eventId,
          `call:${phase}`,
          ok ? "completed" : "failed",
          `LLM call ${callId}: ${slice ? `${phase} (${slice})` : phase}`,
          details.join(" · "),
          "brain",
          ok ? undefined : optionalText(p["errorCategory"]) ?? "call failed",
        ),
      ];
    }
    case "gate_checked": {
      const gate = optionalText(p["gate"]) ?? "gate";
      const passed = p["passed"] === true;
      const detail = optionalText(p["summary"]) ?? (passed ? "passed" : "failed");
      return [
        renderToolCall(
          event.eventId,
          event.eventId,
          `gate:${gate}`,
          passed ? "completed" : "failed",
          `Gate ${gate}: ${passed ? "PASS" : "FAIL"}`,
          `${gate} (round ${event.repairRound}): ${detail}`,
          "eye",
          passed ? undefined : detail,
        ),
      ];
    }
    case "delivery_updated": {
      const reviewer = optionalText(p["reviewerState"]);
      const manager = optionalText(p["managerState"]);
      const parts: string[] = [];
      if (reviewer) parts.push(`Reviewer=${reviewer}`);
      if (manager) parts.push(`Manager=${manager}`);
      const detail = optionalText(p["detail"]);
      if (detail) parts.push(detail);
      return [
        renderAssistant(
          event.eventId,
          `Delivery update (round ${event.repairRound}): ${parts.join(" · ") || "updated"}`,
        ),
      ];
    }
    case "round_finished":
    case "run_terminal": {
      const stopReason = optionalText(p["stopReason"]) ?? "finished";
      const internalReason = optionalText(p["internalReason"]);
      const reportPath = optionalText(p["reportPath"]);
      const finalLine = optionalText(p["finalLine"]);
      const flags = [
        `computationOk=${String(p["computationOk"] === true)}`,
        `evidenceFlushed=${String(p["evidenceFlushed"] === true)}`,
        `innerSeatsArchived=${String(p["innerSeatsArchived"] === true)}`,
        `handoffDelivered=${String(p["handoffDelivered"] === true)}`,
      ].join(", ");
      const lines: string[] = [];
      if (finalLine) {
        lines.push(finalLine);
      } else {
        lines.push(`Round ${event.repairRound} ${event.type === "run_terminal" ? "terminal" : "finished"}: stopReason=${stopReason}`);
      }
      const reasonLine =
        internalReason && internalReason !== stopReason
          ? `stopReason=${stopReason} (internal=${internalReason})`
          : `stopReason=${stopReason}`;
      lines.push(`${reasonLine} · ${flags}`);
      if (reportPath) lines.push(`Report: ${reportPath}`);
      return [renderAssistant(event.eventId, lines.join("\n"))];
    }
    case "seat_rotated": {
      const reason = optionalText(p["reason"]) ?? "rotation";
      const count = optionalNumber(p["seatRotations"]) ?? 1;
      const retained = optionalNumber(p["retainedTokens"]);
      const billed = optionalNumber(p["billedTokens"]);
      const tokPart =
        retained !== null || billed !== null
          ? ` · retained=${retained ?? 0} billed=${billed ?? 0}`
          : "";
      return [
        renderToolCall(
          event.eventId,
          event.eventId,
          "seat:rotate",
          "completed",
          `Inner host seat rotated (#${count})`,
          `Rotated inner seat (${reason})${tokPart}`,
          "wrench",
        ),
      ];
    }
    case "journal_corruption": {
      const offset = optionalNumber(p["offset"]) ?? 0;
      const reason = optionalText(p["reason"]) ?? "invalid journal row";
      return [
        renderAssistant(
          event.eventId,
          `Warning: skipped corrupted pipeline journal line at byte offset ${offset} (${reason}).`,
        ),
      ];
    }
    default:
      return [
        renderAssistant(
          event.eventId,
          `Pipeline event ${event.type} (round ${event.repairRound}, seq=${event.seq}).`,
        ),
      ];
  }
}

/** Extract committed provider-owned `eventId`s from paginated Paseo timeline entries. */
export function extractCommittedEventIds(
  entries: ReadonlyArray<{ readonly item?: unknown }>,
): Set<string> {
  const ids = new Set<string>();
  for (const entry of entries) {
    const item = asRecord(entry?.item);
    if (item === null) continue;
    const itemType = item["type"];
    if (itemType === "assistant_message") {
      const messageId = optionalText(item["messageId"]);
      if (messageId !== null) ids.add(messageId);
    } else if (itemType === "tool_call") {
      const metadata = asRecord(item["metadata"]);
      const metaId = optionalText(metadata?.["arEventId"]);
      if (metaId !== null) ids.add(metaId);
      const callId = optionalText(item["callId"]);
      if (callId !== null) ids.add(callId);
    }
    // Never trust user_message text or clientMessageId for event reconciliation.
  }
  return ids;
}

/** Build compact Paseo session metrics for the observer tab footer/header. */
export function buildSessionMetrics(state: ObserverProgressState): readonly ProviderMetric[] {
  const metrics: ProviderMetric[] = [
    { label: "Mode", value: "Read-only observer" },
    { label: "Round", value: String(state.repairRound) },
  ];
  if (state.stage) metrics.push({ label: "Stage", value: state.stage });
  if (state.profileName) metrics.push({ label: "Profile", value: state.profileName });
  if (state.backendModel) metrics.push({ label: "Model", value: state.backendModel });
  if (state.callCount > 0) metrics.push({ label: "Calls", value: String(state.callCount) });
  if (state.terminal && state.stopReason) {
    metrics.push({
      label: "Outcome",
      value: state.stopReason,
      tone: state.stopReason === "completed" || state.stopReason === "closed" ? "ok" : "warning",
    });
  }
  return metrics;
}

/** Format the read-only composer status reply (Option 1: pure read-only observer). */
export function formatReadOnlyStatusReply(
  state: ObserverProgressState,
  options: { readonly bound: boolean; readonly interrupted?: boolean },
): string {
  if (!options.bound) {
    return [
      "This chat uses the internal AR read-only observer provider (`ar-curator-observer`) and is not bound to an active guided curation seat.",
      "No journal is attached. Guided curation seats are opened automatically by Agents Remember; work and Reviewer BLOCK verdicts reach them only via AR `role_message`, never `paseo send`.",
    ].join("\n");
  }
  const runLine = state.activeRound
    ? "This chat is a read-only observer; the AR guided curation pipeline continues running uninterrupted."
    : "This chat is a read-only observer for an AR guided curation pipeline seat.";
  const interruptNote = options.interrupted
    ? " Stop only clears the local display turn and never signals or cancels `_curate-execution`; real cancellation stays with AR retirement/replacement."
    : "";
  const statusParts: string[] = [
    `round=${state.repairRound}`,
    `stage=${state.stage ?? (state.terminal ? "terminal" : "idle")}`,
    `profile=${state.profileName ?? "unknown"}`,
    `model=${state.backendModel ?? "unknown"}`,
  ];
  if (state.stopReason) statusParts.push(`stopReason=${state.stopReason}`);
  const journalNote = state.journalUnreadable
    ? " (journal temporarily unreadable; showing last known state)"
    : "";
  const reportLine = state.reportPath ? `Report: ${state.reportPath}` : "Report: pending";
  return [
    `${runLine}${interruptNote}`,
    `Current status: ${statusParts.join(" · ")}${journalNote}`,
    reportLine,
    "Work, code-PASS openings, and Reviewer BLOCK triggers reach this seat only via AR `role_message`, never `paseo send`.",
  ].join("\n");
}
