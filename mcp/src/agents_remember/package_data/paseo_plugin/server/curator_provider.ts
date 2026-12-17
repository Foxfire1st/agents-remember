/**
 * Stateless read-only foreground Paseo provider (`ar-curator-observer`) for
 * observing AR's detached guided curation pipeline beside Worker and Reviewer.
 *
 * Protocol coupling: targets `@getpaseo/plugin/server/provider` v1 on pinned
 * Paseo 0.17.4 (`requiresConfiguration: false`, no `command`, zero child
 * processes owned by the Paseo daemon, zero `config.json` edits).
 */
import { watch, type FSWatcher } from "node:fs";
import { dirname } from "node:path";
import type {
  ProviderConnection,
  ProviderEvent,
  ProviderInput,
  ProviderPersistence,
  ProviderRegistration,
} from "@getpaseo/plugin/server/provider";
import {
  CURATOR_OBSERVER_PROVIDER_ID,
  DEFAULT_JOURNAL_PAGE_SIZE,
  applyEventToState,
  buildSessionMetrics,
  createObserverProgressState,
  extractCommittedEventIds,
  formatReadOnlyStatusReply,
  isUuid,
  readJournalPage,
  readObserverBinding,
  renderJournalEvent,
  resolveArStateHome,
  synthesizeReceiptTerminalEvent,
  type CuratorJournalEvent,
  type ObserverBinding,
  type ObserverProgressState,
} from "./curator_events.ts";

const PROVIDER_PROTOCOL_VERSION = 1;
const SUPPORTED_CAPABILITIES = [
  "prompt.message",
  "prompt.steer",
  "session.persistence",
  "session.can_stop_runtime",
  "session.metrics",
] as const;

const OBSERVER_MODEL_ID = "observer";
const OBSERVER_MODEL_LABEL = "Curator Pipeline Observer";
const TIMELINE_RECONCILE_PAGE_SIZE = 200;
const MAX_TIMELINE_RECONCILE_PAGES = 256;
const MAX_JOURNAL_DRAIN_PAGES = 256;
const DEFAULT_POLL_INTERVAL_MS = 250;
const INITIAL_ATTACH_DELAY_MS = 20;

export interface ObserverTimelineCursor {
  readonly epoch: string;
  readonly seq: number;
}

export interface ObserverTimelinePage {
  readonly entries?: ReadonlyArray<{ readonly item?: unknown }>;
  readonly hasOlder?: boolean;
  readonly startCursor?: ObserverTimelineCursor | null;
}

export interface ObserverTimelineClient {
  readonly agents: {
    ref(id: string): {
      readonly timeline: {
        refetch(options?: {
          readonly direction?: "tail" | "before" | "after";
          readonly cursor?: ObserverTimelineCursor;
          readonly limit?: number;
          readonly projection?: "projected";
        }): Promise<ObserverTimelinePage>;
      };
    };
  };
}

export interface CuratorObserverProviderOptions {
  readonly stateHome?: string;
  readonly env?: NodeJS.ProcessEnv;
  readonly pollIntervalMs?: number;
  readonly initialAttachDelayMs?: number;
  readonly journalPageSize?: number;
  readonly timelinePageSize?: number;
}

export interface CuratorObserverController {
  readonly registration: ProviderRegistration;
  attachPaseo(paseo: ObserverTimelineClient | undefined): void;
  notifyAgentAttached(agentId: string, paseo?: ObserverTimelineClient): void;
  stop(): void;
}

interface ActiveObserverSession {
  readonly sessionId: string;
  readonly agentId: string | null;
  readonly cwd: string;
  readonly title: string | undefined;
  readonly historyMode: "replay" | "skip";
  binding: ObserverBinding | null;
  readonly progress: ObserverProgressState;
  readonly emittedEventIds: Set<string>;
  readonly committedEventIds: Set<string>;
  committedReconciled: boolean;
  journalOffset: number;
  activeDisplayTurnId: string | null;
  displayTurnCounter: number;
  reconciling: boolean;
  reconcileQueued: boolean;
  closed: boolean;
  unboundNoticeSent: boolean;
  watcher: FSWatcher | null;
  pollTimer: ReturnType<typeof setInterval> | null;
  attachTimer: ReturnType<typeof setTimeout> | null;
  readonly emit: (event: ProviderEvent) => void;
}

function negotiateCapabilities(offered: readonly string[]): readonly string[] {
  const allowed = new Set<string>(SUPPORTED_CAPABILITIES);
  const negotiated: string[] = [];
  for (const cap of offered) {
    if (allowed.has(cap) && !negotiated.includes(cap)) negotiated.push(cap);
  }
  return negotiated;
}

function persistedAgentId(persistence: ProviderPersistence | undefined): string | null {
  if (!persistence || typeof persistence.data !== "object" || persistence.data === null) {
    return null;
  }
  const raw = (persistence.data as Record<string, unknown>)["agentId"];
  return isUuid(raw) ? raw : null;
}

function buildPersistence(
  agentId: string | null,
  binding: ObserverBinding | null,
  fallback?: ProviderPersistence,
): ProviderPersistence {
  if (binding !== null) {
    return {
      version: 1,
      data: {
        agentId: binding.agentId,
        requestId: binding.requestId,
        journalPath: binding.journalPath,
        generation: binding.heldStoreGeneration,
      },
    };
  }
  if (agentId !== null) {
    return { version: 1, data: { agentId } };
  }
  return fallback ?? { version: 1, data: { unbound: true } };
}

function observerConfigState() {
  return {
    model: OBSERVER_MODEL_ID,
    models: [
      {
        id: OBSERVER_MODEL_ID,
        label: OBSERVER_MODEL_LABEL,
        isDefault: true,
        isSelectable: true,
      },
    ],
    modes: [],
    thinkingOptions: [],
  };
}

/**
 * Create the `ar-curator-observer` Paseo provider registration and lifecycle controller.
 * Shared `paseo` client attachment feeds paginated `historyPrimed` timeline reconciliation.
 */
export function createCuratorObserverProvider(
  options: CuratorObserverProviderOptions = {},
): CuratorObserverController {
  const env = options.env ?? process.env;
  const resolveStateHome = () => options.stateHome ?? resolveArStateHome(env);
  const pollIntervalMs = options.pollIntervalMs ?? DEFAULT_POLL_INTERVAL_MS;
  const initialAttachDelayMs = options.initialAttachDelayMs ?? INITIAL_ATTACH_DELAY_MS;
  const journalPageSize = options.journalPageSize ?? DEFAULT_JOURNAL_PAGE_SIZE;
  const timelinePageSize = options.timelinePageSize ?? TIMELINE_RECONCILE_PAGE_SIZE;

  let paseoClient: ObserverTimelineClient | undefined;
  let stopped = false;

  const connections = new Set<{
    readonly listeners: Set<(event: ProviderEvent) => void>;
    readonly sessions: Map<string, ActiveObserverSession>;
    closed: boolean;
  }>();
  const sessionsByAgentId = new Map<string, ActiveObserverSession>();

  const teardownSession = (session: ActiveObserverSession): void => {
    session.closed = true;
    if (session.attachTimer !== null) {
      clearTimeout(session.attachTimer);
      session.attachTimer = null;
    }
    if (session.pollTimer !== null) {
      clearInterval(session.pollTimer);
      session.pollTimer = null;
    }
    if (session.watcher !== null) {
      try {
        session.watcher.close();
      } catch {
        // Ignore close errors on already-removed directories.
      }
      session.watcher = null;
    }
    if (session.agentId !== null && sessionsByAgentId.get(session.agentId) === session) {
      sessionsByAgentId.delete(session.agentId);
    }
  };

  const openDisplayTurn = (session: ActiveObserverSession, reason: string): string => {
    if (session.activeDisplayTurnId !== null) return session.activeDisplayTurnId;
    session.displayTurnCounter += 1;
    const turnId = `ar-obs-r${session.progress.repairRound}-${session.displayTurnCounter}-${reason}`;
    session.activeDisplayTurnId = turnId;
    session.emit({
      type: "session.turn",
      sessionId: session.sessionId,
      turnId,
      state: "started",
    });
    return turnId;
  };

  const completeDisplayTurn = (session: ActiveObserverSession): void => {
    if (session.activeDisplayTurnId === null) return;
    const turnId = session.activeDisplayTurnId;
    session.activeDisplayTurnId = null;
    session.emit({
      type: "session.turn",
      sessionId: session.sessionId,
      turnId,
      state: "completed",
      metrics: buildSessionMetrics(session.progress),
    });
  };

  const publishMetrics = (session: ActiveObserverSession): void => {
    session.emit({
      type: "session.metrics",
      sessionId: session.sessionId,
      metrics: buildSessionMetrics(session.progress),
    });
  };

  const readCommittedIds = async (
    client: ObserverTimelineClient,
    agentId: string,
  ): Promise<Set<string> | null> => {
    const ids = new Set<string>();
    const seenCursors = new Set<string>();
    let cursor: ObserverTimelineCursor | undefined;
    try {
      for (let pageIndex = 0; pageIndex < MAX_TIMELINE_RECONCILE_PAGES; pageIndex += 1) {
        const page = await client.agents.ref(agentId).timeline.refetch(
          cursor === undefined
            ? { direction: "tail", limit: timelinePageSize, projection: "projected" }
            : { direction: "before", cursor, limit: timelinePageSize, projection: "projected" },
        );
        if (Array.isArray(page?.entries)) {
          for (const id of extractCommittedEventIds(page.entries)) ids.add(id);
        }
        if (page?.hasOlder !== true || !page.startCursor) break;
        const key = `${page.startCursor.epoch}:${page.startCursor.seq}`;
        if (seenCursors.has(key)) break;
        seenCursors.add(key);
        cursor = page.startCursor;
      }
      return ids;
    } catch {
      return null;
    }
  };

  const emitJournalEvent = (
    session: ActiveObserverSession,
    event: CuratorJournalEvent,
    reconcilingHistory: boolean,
  ): void => {
    applyEventToState(session.progress, event);
    if (session.committedEventIds.has(event.eventId) || session.emittedEventIds.has(event.eventId)) {
      return;
    }
    session.emittedEventIds.add(event.eventId);

    const startsRound = event.type === "run_started" || event.type === "round_started";
    const finishesRound = event.type === "round_finished" || event.type === "run_terminal";
    if (!reconcilingHistory && startsRound) {
      openDisplayTurn(session, "live");
    }
    for (const item of renderJournalEvent(event)) {
      session.emit({
        type: "timeline.item",
        sessionId: session.sessionId,
        item,
        timestamp: event.timestamp,
      });
    }
    if (!reconcilingHistory && finishesRound) {
      completeDisplayTurn(session);
    }
  };

  const drainJournalPages = (session: ActiveObserverSession, reconcilingHistory: boolean): void => {
    const binding = session.binding;
    if (binding === null || session.closed) return;
    const stateHome = resolveStateHome();
    let emittedAny = false;
    let hasMore = false;
    for (let pageCount = 0; pageCount < MAX_JOURNAL_DRAIN_PAGES; pageCount += 1) {
      const page = readJournalPage(stateHome, binding.agentId, binding.requestId, binding.journalPath, {
        startOffset: session.journalOffset,
        pageSize: journalPageSize,
        lastSeq: session.progress.lastSeq,
      });
      if (page.unreadable) {
        session.progress.journalUnreadable = true;
        hasMore = false;
        break;
      }
      session.progress.journalUnreadable = false;
      session.journalOffset = page.nextOffset;
      for (const event of page.events) {
        const beforeCount = session.emittedEventIds.size;
        emitJournalEvent(session, event, reconcilingHistory);
        if (session.emittedEventIds.size > beforeCount) emittedAny = true;
      }
      hasMore = page.hasMore;
      if (!hasMore) break;
    }

    // Reconstruct terminal outcome from authoritative receipt only after journal pages are drained.
    if (!hasMore) {
      const synthesized = synthesizeReceiptTerminalEvent(binding, session.progress);
      if (synthesized !== null) {
        const beforeCount = session.emittedEventIds.size;
        emitJournalEvent(session, synthesized, reconcilingHistory);
        if (session.emittedEventIds.size > beforeCount) emittedAny = true;
      }
    } else {
      session.reconcileQueued = true;
    }

    if (session.progress.activeRound && !session.progress.terminal) {
      openDisplayTurn(session, "stream");
    } else if (!session.progress.activeRound && session.activeDisplayTurnId !== null) {
      completeDisplayTurn(session);
    }
    if (emittedAny) {
      publishMetrics(session);
    }
  };

  const ensureJournalWatcher = (session: ActiveObserverSession): void => {
    if (session.closed || session.binding === null) return;
    if (session.watcher === null) {
      try {
        const journalDir = dirname(session.binding.journalPath);
        session.watcher = watch(journalDir, () => {
          void reconcileAndTail(session);
        });
        session.watcher.on("error", () => {
          // Polling timer keeps tailing safely if fs.watch drops.
        });
      } catch {
        // Directory may not exist yet or watch limit reached; polling handles it.
      }
    }
    if (session.pollTimer === null && pollIntervalMs > 0) {
      session.pollTimer = setInterval(() => {
        if (session.closed) return;
        void reconcileAndTail(session);
      }, pollIntervalMs);
      session.pollTimer.unref?.();
    }
  };

  const reconcileAndTail = async (session: ActiveObserverSession): Promise<void> => {
    if (session.closed || stopped) return;
    if (session.reconciling) {
      session.reconcileQueued = true;
      return;
    }
    session.reconciling = true;
    try {
      // Refresh binding on each reconcile in case receipt/binding was updated between rounds.
      if (session.agentId !== null) {
        const latestBinding = readObserverBinding(resolveStateHome(), session.agentId);
        if (latestBinding !== null) {
          const changedJournal =
            session.binding === null ||
            session.binding.journalPath !== latestBinding.journalPath ||
            session.binding.requestId !== latestBinding.requestId;
          session.binding = latestBinding;
          if (changedJournal) {
            session.journalOffset = 0;
            session.committedReconciled = false;
          }
          if (latestBinding.profileName && !session.progress.profileName) {
            session.progress.profileName = latestBinding.profileName;
          }
          if (latestBinding.profileModel && !session.progress.backendModel) {
            session.progress.backendModel = latestBinding.profileModel;
          }
          if (latestBinding.reportPath && !session.progress.reportPath) {
            session.progress.reportPath = latestBinding.reportPath;
          }
          if (latestBinding.leafId && !session.progress.leafId) {
            session.progress.leafId = latestBinding.leafId;
          }
        }
      }

      if (session.binding === null) {
        if (!session.unboundNoticeSent) {
          session.unboundNoticeSent = true;
          const noticeId = `ar-unbound-${session.sessionId}`;
          session.emit({
            type: "timeline.item",
            sessionId: session.sessionId,
            item: {
              id: noticeId,
              type: "assistant_message",
              text: formatReadOnlyStatusReply(session.progress, { bound: false }),
              messageId: noticeId,
            },
          });
        }
        return;
      }

      let reconcilingHistory = false;
      if (!session.committedReconciled && session.agentId !== null) {
        if (paseoClient === undefined) {
          if (session.historyMode === "replay") {
            ensureJournalWatcher(session);
            return;
          }
        } else {
          const committed = await readCommittedIds(paseoClient, session.agentId);
          if (session.closed) return;
          if (committed !== null) {
            session.committedEventIds.clear();
            for (const id of committed) session.committedEventIds.add(id);
            session.committedReconciled = true;
            session.journalOffset = 0;
            reconcilingHistory = true;
          } else if (session.historyMode === "replay") {
            ensureJournalWatcher(session);
            return;
          }
        }
      }

      drainJournalPages(session, reconcilingHistory);
      ensureJournalWatcher(session);
    } finally {
      session.reconciling = false;
      if (session.reconcileQueued && !session.closed && !stopped) {
        session.reconcileQueued = false;
        void reconcileAndTail(session);
      }
    }
  };

  const handlePrompt = async (
    session: ActiveObserverSession,
    input: Extract<ProviderInput, { type: "session.prompt" }>,
  ): Promise<void> => {
    const clientMessageId = input.prompt.clientMessageId;
    const replyText = formatReadOnlyStatusReply(session.progress, {
      bound: session.binding !== null,
    });
    const replyId = `ar-readonly-reply-${clientMessageId}`;

    if (session.activeDisplayTurnId !== null) {
      session.emit({
        type: "session.prompt_result",
        sessionId: session.sessionId,
        clientMessageId,
        result: { type: "steer", turnId: session.activeDisplayTurnId },
      });
      session.emit({
        type: "timeline.item",
        sessionId: session.sessionId,
        item: {
          id: replyId,
          type: "assistant_message",
          text: replyText,
          messageId: replyId,
        },
        timestamp: new Date().toISOString(),
      });
      return;
    }

    const turnId = `ar-readonly-turn-${clientMessageId}`;
    session.emit({
      type: "session.prompt_result",
      sessionId: session.sessionId,
      clientMessageId,
      result: { type: "turn", turnId },
    });
    session.emit({
      type: "session.turn",
      sessionId: session.sessionId,
      turnId,
      state: "started",
    });
    session.emit({
      type: "timeline.item",
      sessionId: session.sessionId,
      item: {
        id: replyId,
        type: "assistant_message",
        text: replyText,
        messageId: replyId,
      },
      timestamp: new Date().toISOString(),
    });
    session.emit({
      type: "session.turn",
      sessionId: session.sessionId,
      turnId,
      state: "completed",
      metrics: buildSessionMetrics(session.progress),
    });

    // If the pipeline round is still running after an auto/replace prompt, resume live display.
    if (session.binding !== null && session.progress.activeRound && !session.progress.terminal) {
      openDisplayTurn(session, "resume");
      void reconcileAndTail(session);
    }
  };

  const handleInterrupt = async (
    session: ActiveObserverSession,
    input: Extract<ProviderInput, { type: "session.interrupt" }>,
  ): Promise<void> => {
    // Unconditionally display-only: NEVER signals or cancels `_curate-execution`.
    const activeTurnId = session.activeDisplayTurnId;
    if (activeTurnId === null) {
      // Idle interrupt: acknowledge cleanly without inventing a bogus canceled turn.
      session.emit({ type: "request.completed", requestId: input.requestId });
      return;
    }

    session.activeDisplayTurnId = null;
    session.emit({
      type: "session.turn",
      sessionId: session.sessionId,
      turnId: activeTurnId,
      state: "canceled",
      error: { message: "Display turn interrupted (read-only observer; AR pipeline continues)." },
    });
    session.emit({ type: "request.completed", requestId: input.requestId });

    // Drain any racing journal rows (including a real terminal event) immediately.
    drainJournalPages(session, false);

    const noticeId = `ar-interrupt-reply-${input.requestId}`;
    session.emit({
      type: "timeline.item",
      sessionId: session.sessionId,
      item: {
        id: noticeId,
        type: "assistant_message",
        text: formatReadOnlyStatusReply(session.progress, {
          bound: session.binding !== null,
          interrupted: true,
        }),
        messageId: noticeId,
      },
      timestamp: new Date().toISOString(),
    });

    // Keep watcher live and resume live display turn if AR pipeline is still running.
    if (session.binding !== null && session.progress.activeRound && !session.progress.terminal) {
      openDisplayTurn(session, "continued");
      ensureJournalWatcher(session);
    }
  };

  const registration: ProviderRegistration = {
    id: CURATOR_OBSERVER_PROVIDER_ID,
    label: "Curator Pipeline",
    description: "Read-only foreground observer for AR guided curation pipeline seats.",
    requiresConfiguration: false,
    async status() {
      return { available: true };
    },
    async connect(request): Promise<ProviderConnection> {
      const capabilities = negotiateCapabilities(request.capabilities);
      const state = {
        listeners: new Set<(event: ProviderEvent) => void>(),
        sessions: new Map<string, ActiveObserverSession>(),
        closed: false,
      };
      connections.add(state);

      const emit = (event: ProviderEvent): void => {
        if (state.closed) return;
        for (const listener of state.listeners) listener(event);
      };

      return {
        version: PROVIDER_PROTOCOL_VERSION,
        capabilities,
        onEvent(listener) {
          state.listeners.add(listener);
          return () => {
            state.listeners.delete(listener);
          };
        },
        async send(input: ProviderInput): Promise<void> {
          switch (input.type) {
            case "catalog":
              emit({
                type: "catalog",
                requestId: input.requestId,
                catalog: {
                  models: [
                    {
                      id: OBSERVER_MODEL_ID,
                      label: OBSERVER_MODEL_LABEL,
                      isDefault: true,
                      isSelectable: true,
                    },
                  ],
                  modes: [],
                  defaultModel: OBSERVER_MODEL_ID,
                },
              });
              return;

            case "session.open": {
              const existing = state.sessions.get(input.sessionId);
              if (existing) teardownSession(existing);

              const envAgentId = input.config.env["PASEO_AGENT_ID"];
              const agentId = isUuid(envAgentId)
                ? envAgentId
                : persistedAgentId(input.persistence);
              const binding =
                agentId !== null ? readObserverBinding(resolveStateHome(), agentId) : null;

              // Deduplicate any stale session bound to the same agentId.
              if (agentId !== null) {
                const prior = sessionsByAgentId.get(agentId);
                if (prior && prior.sessionId !== input.sessionId) {
                  teardownSession(prior);
                }
              }

              const session: ActiveObserverSession = {
                sessionId: input.sessionId,
                agentId,
                cwd: input.config.cwd,
                title: input.config.title,
                historyMode: input.history,
                binding,
                progress: createObserverProgressState(binding),
                emittedEventIds: new Set<string>(),
                committedEventIds: new Set<string>(),
                committedReconciled: false,
                journalOffset: 0,
                activeDisplayTurnId: null,
                displayTurnCounter: 0,
                reconciling: false,
                reconcileQueued: false,
                closed: false,
                unboundNoticeSent: false,
                watcher: null,
                pollTimer: null,
                attachTimer: null,
                emit,
              };
              state.sessions.set(input.sessionId, session);
              if (agentId !== null) sessionsByAgentId.set(agentId, session);

              emit({
                type: "session.opened",
                requestId: input.requestId,
                sessionId: input.sessionId,
                capabilities,
                restoration: "core",
                persistence: buildPersistence(agentId, binding, input.persistence),
                title: input.config.title,
                cwd: input.config.cwd,
              });
              emit({
                type: "session.config",
                sessionId: input.sessionId,
                config: observerConfigState(),
              });
              emit({
                type: "session.ready",
                requestId: input.requestId,
                sessionId: input.sessionId,
              });

              // Schedule post-subscription reconciliation so events arrive after
              // Paseo's agent-manager attaches `subscribeToSession`.
              session.attachTimer = setTimeout(() => {
                session.attachTimer = null;
                void reconcileAndTail(session);
              }, initialAttachDelayMs);
              session.attachTimer.unref?.();
              return;
            }

            case "session.prompt": {
              const session = state.sessions.get(input.sessionId);
              if (!session) {
                emit({
                  type: "session.prompt_result",
                  sessionId: input.sessionId,
                  clientMessageId: input.prompt.clientMessageId,
                  result: { type: "failed", error: { message: "Observer session is not open." } },
                });
                return;
              }
              await handlePrompt(session, input);
              return;
            }

            case "session.interrupt": {
              const session = state.sessions.get(input.sessionId);
              if (!session) {
                emit({ type: "request.completed", requestId: input.requestId });
                return;
              }
              await handleInterrupt(session, input);
              return;
            }

            case "session.can_stop_runtime": {
              const session = state.sessions.get(input.sessionId);
              const canStop = session ? !session.progress.activeRound : true;
              emit({
                type: "session.can_stop_runtime",
                requestId: input.requestId,
                sessionId: input.sessionId,
                canStop,
              });
              return;
            }

            case "session.close": {
              const session = state.sessions.get(input.sessionId);
              if (session) {
                teardownSession(session);
                state.sessions.delete(input.sessionId);
              }
              emit({ type: "request.completed", requestId: input.requestId });
              return;
            }

            default:
              if ("requestId" in input && typeof input.requestId === "string") {
                emit({
                  type: "request.failed",
                  requestId: input.requestId,
                  error: {
                    code: "unsupported",
                    message: `ar-curator-observer does not support ${input.type}`,
                  },
                });
              }
              return;
          }
        },
        async close(): Promise<void> {
          state.closed = true;
          for (const session of state.sessions.values()) {
            teardownSession(session);
          }
          state.sessions.clear();
          state.listeners.clear();
          connections.delete(state);
        },
      };
    },
  };

  return {
    registration,
    attachPaseo(paseo) {
      if (stopped || paseo === undefined) return;
      paseoClient = paseo;
      for (const session of sessionsByAgentId.values()) {
        if (!session.closed && !session.committedReconciled) {
          void reconcileAndTail(session);
        }
      }
    },
    notifyAgentAttached(agentId, paseo) {
      if (stopped) return;
      if (paseo !== undefined) paseoClient = paseo;
      const session = sessionsByAgentId.get(agentId);
      if (session && !session.closed) {
        if (session.attachTimer !== null) {
          clearTimeout(session.attachTimer);
          session.attachTimer = null;
        }
        void reconcileAndTail(session);
      }
    },
    stop() {
      stopped = true;
      paseoClient = undefined;
      for (const conn of connections) {
        conn.closed = true;
        for (const session of conn.sessions.values()) {
          teardownSession(session);
        }
        conn.sessions.clear();
        conn.listeners.clear();
      }
      connections.clear();
      sessionsByAgentId.clear();
    },
  };
}
