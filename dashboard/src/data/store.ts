import { useStore } from 'zustand';
import { createStore } from 'zustand/vanilla';

import type { ObserverEvent } from '../types/event';
import type {
Analytics,
BuildCurrentness,
CloseoutQueueNode,
EnclosureNode,
Metrics,
ServingBuild,
TaskCounts,
TaskEntry,
WorkspaceProjection,
} from '../types/projection';
import { ConditionalReads } from './conditionalReads';
import { stableEquals,stampServed } from './servedAges';
import { TaskDocumentResources } from './taskDocuments';

// A defaulted list read keeps `applySnapshotState`'s complexity under the lint budget: the `??` lives
// here, in a separate function, rather than adding a branch inside the snapshot applier.
const asList = <T>(value: T[] | undefined): T[] => value ?? [];

export type ConnState = 'connecting' | 'live' | 'signal-lost';

export interface DashboardState {
  conn: ConnState;
  generatedAt: string | null;
  // A monotonic generation counter bumped by `reset()`. The dev bench reuses ONE store across scenarios;
  // keying the engine-room canvas by `gen` forces a clean REMOUNT on a scenario switch, so an exiting
  // failure overlay (e.g. the FleetingEnclosure) from the previous mode can't orphan and bleed through. In
  // production nothing calls `reset()`, so `gen` stays 0 and the canvas is never remounted by it.
  gen: number;
  tasks: Record<string, TaskEntry>;
  taskDocuments: TaskDocumentResources;
  changeSets: ConditionalReads;
  changeSetFiles: ConditionalReads;
  intentSummaries: ConditionalReads;
  taskCounts: TaskCounts;
  enclosures: Record<string, EnclosureNode>; // keyed by `enclosure`
  activeWorktreeGroups: string[]; // worktree-group basenames with a live enclosure (Topology scope)
  closeoutQueues: CloseoutQueueNode[]; // projected sprint closeout queues (L8)
  metrics: Metrics | null;
  analytics: Analytics | null;
  // The boot-time serving stamp (260703-L15): which build/process is answering. Rides the
  // snapshot; rendered muted in the top bar so a stale server is visible at a glance.
  servingBuild: ServingBuild | null;
  buildCurrentness: BuildCurrentness | null;
  servingProcessId: number | null;
  events: ObserverEvent[]; // raw observer feed retained client-side until reset/reload
  eventsHydrated: boolean;
  // The newest event timestamp the store knows, from the /api/events `ready`
  // marker -- which names the last feed even when the replay window holds
  // nothing (MIK-R114 rule 8: the panel says when the river was last fed).
  eventsLastTs: string | null;
  suppressedAttentionIds: Record<string, true>;
  /** Monotonic revision bumped when the Settings tab saves user settings. */
  settingsRevision: number;
  setConn: (conn: ConnState) => void;
  applySnapshot: (projection: WorkspaceProjection) => void;
  applyDelta: (event: string, data: unknown) => void;
  pushEvent: (line: string) => void;
  markEventsHydrated: (lastEventTs?: string | null) => void;
  suppressAttention: (ids: readonly string[]) => void;
  releaseAttention: (ids: readonly string[]) => void;
  bumpSettingsRevision: () => void;
  reset: () => void;
}

// The Event River keeps a bounded sliding window of the raw observer feed in memory: newest
// retained, oldest dropped past the window. This is a memory bound for a long-lived tab (not the
// silent newest-N display cap that masked backend overload) — the backend observer-log retention
// is the real history bound, and EventRiver virtualizes the window so render cost stays flat.
const EVENT_WINDOW = 2000;

// ── The change gate (260703-L15) ────────────────────────────────────────────────────────
// Both apply paths are IDENTITY-PRESERVING: an arriving node that stable-equals the stored
// one (volatile age fields ignored — data/servedAges.ts mirrors serving/delta.py) keeps the
// EXISTING object, and an apply in which nothing changed performs NO store write at all. A
// long-lived tab receiving reconnect snapshots or redundant deltas therefore allocates
// nothing and re-renders nothing; applied nodes are age-anchored via `stampServed` so
// staleness displays advance locally between real emissions.

/** Reuse the current value when the incoming one is stable-equal (keeps identity + anchor). */
const reuse = <T>(current: T, incoming: T): T =>
  stableEquals(current, incoming) ? current : incoming;

/**
 * Merge an incoming collection into the id-keyed map, reusing every stable-equal node.
 * Returns the EXISTING map object when nothing changed (added/updated/removed).
 */
const mergeKeyed = <T extends object>(
  existing: Record<string, T>,
  incoming: T[],
  key: (item: T) => string,
): Record<string, T> => {
  const next: Record<string, T> = {};
  let changed = false;
  for (const item of incoming) {
    const ident = key(item);
    const current = existing[ident];
    if (current !== undefined && stableEquals(current, item)) {
      next[ident] = current;
    } else {
      stampServed(item);
      next[ident] = item;
      changed = true;
    }
  }
  if (!changed && Object.keys(existing).length === incoming.length) return existing;
  return next;
};

// The analytics object replaces wholesale (matching the wire protocol), so each replacement
// re-anchors every age-bearing node it carries — their served ages are fresh at that moment.
const stampAnalytics = (analytics: Analytics | null): void => {
  if (!analytics) return;
  const at = Date.now();
  const collections: (readonly object[] | undefined)[] = [
    analytics.driftSnapshots,
    analytics.toolReports,
    analytics.attentionQueue,
    analytics.engineProcesses,
  ];
  for (const list of collections) {
    for (const node of list ?? []) stampServed(node, at);
  }
};

const upsert = <T>(
  collection: Record<string, T>,
  item: T,
  key: (item: T) => string,
): Record<string, T> => ({ ...collection, [key(item)]: item });

const remove = <T>(collection: Record<string, T>, id: string): Record<string, T> => {
  const next = { ...collection };
  delete next[id];
  return next;
};

const pruneSuppressedAttention = (
  suppressed: Record<string, true>,
  analytics: Analytics | null,
): Record<string, true> => {
  const ids = Object.keys(suppressed);
  if (ids.length === 0) return suppressed;
  const liveIds = new Set((analytics?.attentionQueue ?? []).map((item) => item.id));
  const kept = ids.filter((id) => liveIds.has(id));
  if (kept.length === ids.length) return suppressed;
  return Object.fromEntries(kept.map((id) => [id, true]));
};

type DeltaReducer = (state: DashboardState, data: unknown) => Partial<DashboardState> | null;

const BUILD_MODES: ReadonlySet<unknown> = new Set(['installed', 'checkout']);
const BUILD_STATES: ReadonlySet<unknown> = new Set(['current', 'stale', 'unknown']);
const BUILD_CURRENTNESS_TEXT = new Set([
  'firstSeenAt',
  'installedDigest',
  'loadedDigest',
  'reason',
  'remedy',
]);

// The `buildCurrentness` frame is a checked parse, not a cast: it reads as the producer's
// BuildCurrentnessPayload (two literal fields, optional text, no other key) or it is dropped.
function readsAsBuildCurrentness(data: unknown): data is BuildCurrentness {
  if (typeof data !== 'object' || data === null || Array.isArray(data)) return false;
  if (!('mode' in data) || !BUILD_MODES.has(data.mode)) return false;
  if (!('state' in data) || !BUILD_STATES.has(data.state)) return false;
  return Object.entries(data).every(
    ([key, value]) =>
      key === 'mode' || key === 'state' || (BUILD_CURRENTNESS_TEXT.has(key) && typeof value === 'string'),
  );
}

const DELTA_REDUCERS: Record<string, DeltaReducer> = {
  buildCurrentness: (state, data) => {
    if (!readsAsBuildCurrentness(data)) return null;
    return stableEquals(state.buildCurrentness, data) ? null : { buildCurrentness: data };
  },
  task: (state, data) => {
    const node = data as TaskEntry;
    if (stableEquals(state.tasks[node.key], node)) return null;
    stampServed(node);
    return { tasks: upsert(state.tasks, node, (item) => item.key) };
  },
  'task.removed': (state, data) => {
    const { key } = data as { key: string };
    return key in state.tasks ? { tasks: remove(state.tasks, key) } : null;
  },
  taskCounts: (state, data) => {
    const taskCounts = data as TaskCounts;
    return stableEquals(state.taskCounts, taskCounts) ? null : { taskCounts };
  },
  enclosure: (state, data) => {
    const node = data as EnclosureNode;
    if (stableEquals(state.enclosures[node.enclosure], node)) return null;
    stampServed(node);
    return { enclosures: upsert(state.enclosures, node, (x) => x.enclosure) };
  },
  'enclosure.removed': (state, data) => {
    const { enclosure } = data as { enclosure: string };
    return enclosure in state.enclosures
      ? { enclosures: remove(state.enclosures, enclosure) }
      : null;
  },
  activeWorktreeGroups: (state, data) => {
    // Whole-value replacement (a bare list, no key) — see serving/delta.py.
    const { activeWorktreeGroups } = data as { activeWorktreeGroups: string[] };
    if (stableEquals(state.activeWorktreeGroups, activeWorktreeGroups)) return null;
    return { activeWorktreeGroups };
  },
  metrics: (state, data) => {
    const metrics = data as Metrics;
    return stableEquals(state.metrics, metrics) ? null : { metrics };
  },
  analytics: (state, data) => {
    const analytics = data as Analytics;
    if (stableEquals(state.analytics, analytics)) return null;
    stampAnalytics(analytics);
    return {
      analytics,
      suppressedAttentionIds: pruneSuppressedAttention(state.suppressedAttentionIds, analytics),
    };
  },
};

// The state channel's named deltas, merged into the flat id-keyed maps. The server diffs
// consecutive projections on their STABLE forms (serving/delta.py) and emits upserts /
// `*.removed` markers; `metrics` / `analytics` arrive as whole-object replacements. Returns
// `null` when the delta would not change the store — the caller then skips the write.
function reduceDelta(
  state: DashboardState,
  event: string,
  data: unknown,
): Partial<DashboardState> | null {
  const reducer = DELTA_REDUCERS[event];
  return reducer === undefined ? null : reducer(state, data);
}

function snapshotUnchanged(state: DashboardState, incoming: Partial<DashboardState>): boolean {
  return (Object.keys(incoming) as (keyof DashboardState)[]).every(
    (key) => incoming[key] === state[key],
  );
}

function applySnapshotState(
  state: DashboardState,
  set: (partial: Partial<DashboardState>) => void,
  projection: WorkspaceProjection,
): void {
  const tasks = mergeKeyed(state.tasks, projection.tasks, (task) =>
    task.key,
  );
  const taskCounts = reuse(state.taskCounts, projection.taskCounts);
  const enclosures = mergeKeyed(state.enclosures, projection.enclosures, (x) => x.enclosure);
  const activeWorktreeGroups = reuse(
    state.activeWorktreeGroups,
    projection.activeWorktreeGroups ?? [],
  );
  const closeoutQueues = reuse(state.closeoutQueues, asList(projection.closeoutQueues));
  const metrics = reuse(state.metrics, projection.metrics);
  const analytics = reuse(state.analytics, projection.analytics);
  if (analytics !== state.analytics) stampAnalytics(analytics);
  const servingBuild = reuse(state.servingBuild, projection.servingBuild ?? null);
  const buildCurrentness = reuse(state.buildCurrentness, projection.buildCurrentness ?? null);
  const servingProcessId = projection.servingProcessId ?? null;
  const suppressedAttentionIds = pruneSuppressedAttention(state.suppressedAttentionIds, analytics);
  const incoming = {
    tasks,
    taskCounts,
    enclosures,
    activeWorktreeGroups,
    closeoutQueues,
    metrics,
    analytics,
    servingBuild,
    buildCurrentness,
    servingProcessId,
    suppressedAttentionIds,
  };
  const unchanged = snapshotUnchanged(state, incoming);
  // An unchanged snapshot (a reconnect while idle) is a NO-OP: zero store writes.
  if (unchanged && state.conn === 'live') return;
  set({
    conn: 'live',
    // `generatedAt` is the stamp of the last APPLIED content (the top bar's "@ hh:mm:ss"),
    // so an unchanged re-snapshot must not advance it — ages and stamp stay coherent.
    generatedAt: unchanged ? state.generatedAt : projection.generatedAt,
    ...incoming,
  });
}

type WorkspaceState = Pick<
  DashboardState,
  | 'generatedAt'
  | 'tasks'
  | 'taskDocuments'
  | 'changeSets'
  | 'changeSetFiles'
  | 'intentSummaries'
  | 'taskCounts'
  | 'enclosures'
  | 'activeWorktreeGroups'
  | 'closeoutQueues'
  | 'metrics'
  | 'analytics'
  | 'servingBuild'
  | 'buildCurrentness'
  | 'servingProcessId'
  | 'events'
  | 'eventsHydrated'
  | 'eventsLastTs'
  | 'suppressedAttentionIds'
  | 'settingsRevision'
>;

const emptyWorkspace = (): WorkspaceState => ({
  generatedAt: null,
  tasks: {},
  taskDocuments: new TaskDocumentResources(),
  changeSets: new ConditionalReads(256),
  changeSetFiles: new ConditionalReads(64, 16 * 1024 * 1024),
  intentSummaries: new ConditionalReads(128),
  taskCounts: { planned: 0, started: 0, aborted: 0, completed: 0, works: 0, waiting: 0, paused: 0, unknown: 0 },
  enclosures: {},
  activeWorktreeGroups: [],
  closeoutQueues: [],
  metrics: null,
  analytics: null,
  servingBuild: null,
  buildCurrentness: null,
  servingProcessId: null,
  events: [],
  eventsHydrated: false,
  eventsLastTs: null,
  suppressedAttentionIds: {},
  settingsRevision: 0,
});

export const dashboardStore = createStore<DashboardState>((set, get) => ({
  conn: 'connecting',
  gen: 0,
  ...emptyWorkspace(),
  setConn: (conn) => {
    if (get().conn !== conn) set({ conn });
  },
  applySnapshot: (projection) => {
    applySnapshotState(get(), set, projection);
  },
  applyDelta: (event, data) => {
    const partial = reduceDelta(get(), event, data);
    if (partial !== null) set(partial);
  },
  pushEvent: (line) =>
    set((state) => {
      try {
        const event = JSON.parse(line) as ObserverEvent;
        const next = [...state.events, event];
        // Slide the window: drop the oldest once past the bound so a long-lived tab never grows
        // the buffer without limit.
        const events = next.length > EVENT_WINDOW ? next.slice(next.length - EVENT_WINDOW) : next;
        return { events, eventsHydrated: true };
      } catch {
        return {}; // ignore malformed lines; never break the feed
      }
    }),
  markEventsHydrated: (lastEventTs) =>
    set((state) => ({
      eventsHydrated: true,
      eventsLastTs:
        typeof lastEventTs === 'string'
          ? lastEventTs
          : (state.events.at(-1)?.ts ?? state.eventsLastTs),
    })),
  suppressAttention: (ids) =>
    set((state) => ({
      suppressedAttentionIds: {
        ...state.suppressedAttentionIds,
        ...Object.fromEntries(ids.map((id) => [id, true])),
      },
    })),
  releaseAttention: (ids) =>
    set((state) => {
      const next = { ...state.suppressedAttentionIds };
      for (const id of ids) delete next[id];
      return { suppressedAttentionIds: next };
    }),
  bumpSettingsRevision: () =>
    set((state) => ({
      settingsRevision: state.settingsRevision + 1,
    })),
  // Clear everything back to an empty workspace and bump `gen` (see the `gen` field). The dev bench calls
  // this when a scenario mounts so the next mode starts from a clean slate with no overlay bleed.
  reset: () =>
    set((state) => ({
      gen: state.gen + 1,
      ...emptyWorkspace(),
    })),
}));

export const useDashboard = <T>(selector: (state: DashboardState) => T): T =>
  useStore(dashboardStore, selector);
