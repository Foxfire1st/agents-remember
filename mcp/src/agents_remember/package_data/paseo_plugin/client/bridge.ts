import { documentSidebar, isDocumentPage, setEmbedPageMode } from "./sidebar";
import { PLUGIN_ID } from "./look";
import { startHierarchy, type HierarchyClient } from "./hierarchy";
import { readSelectedChats, watchSelectedChats } from "./selection";
import { PICK_ABILITY, startTrayChannel } from "./pick";
import type { PluginPage } from "./page";

// The control channel between the AR dashboard and the app it frames.
//
//   dashboard -> app   { type: "ar.open", agentId, workspaceId? } | { type: "ar.open", workspaceId }
//                      { type: "ar.ping" } | { type: "ar.hello", capabilities }
//   app -> dashboard   { source: "ar-plugin", type: "ready" | "shown" | "error" | "pong", ... }
//                      { source: "ar-plugin", type: "navigated" | "on-chat" | "load-failed", agentId }
//                      { source: "ar-plugin", type: "showing", agentId | null }
//   the tray's part    { type: "ar.tray" | "ar.tray-space" } and "pick", "pick-unavailable",
//                      "composer", "composer-unavailable": client/pick.ts
//
// Each side says what it can do. The plugin names its abilities in `ready` and in every `pong`
// (PLUGIN_ABILITIES); a dashboard that reads this answers `ready` with `ar.hello` and its own
// list. A side that says nothing is an older build: it is served as before, and it is sent
// nothing it did not ask for. `navigated`, `on-chat`, `load-failed` and `showing` go only to a
// dashboard that said it reads them, and the tray's messages only to one that said `pick`.
//
// `showing` names the chat the application shows, whoever moved it there: a dashboard request
// or Paseo's own list (MIK-R188 rule 7, the tray's default target). It is told at the hello and
// then on each change, read as the pick's provenance reads it (`visibleChatAgent` below); it is
// display evidence like `shown`, and the bridge navigates nothing for it.
//
// A document page names the agent's workspace in `ar.open` for the record; navigation itself
// carries the agent alone, because the supported `navigation.openAgent({agentId})` resolves the
// agent's workspace from the application's own session (@getpaseo/server 0.16.2:
// resolveNavigateToAgent reads sessions/agents before navigating to that workspace with the
// agent target). The bridge never invents a workspace hop of its own.
//
// `shown` is display evidence, never navigation receipt: an opened agent is reported only when
// the shared sign below is satisfied for it — the frame's route names its workspace as exact
// path segments, the stored tab layout under the exact key names it as the shown pane's
// focused tab, within the focused pane (or document-wide when no pane wrapper exists) the
// visible desktop tab strip agrees and an agent chat is visibly mounted with no loading/error
// pane — evaluated at once when the display already satisfies the request and re-evaluated on
// later observations. A screen that never appears is never reported, so the dashboard's
// deadline ends the request.
//
// `on-chat` is the same sign without its last part: the application is on the agent's chat,
// its header and its input are that agent's, while the conversation may still be loading. It
// is sent once per request, before `shown`.
//
// `load-failed` ends a request in place of `shown`: on the agent's chat the application shows
// its own pane for a host that could not load the agent, with its own Retry. The dashboard
// then waits for nothing; what the pane says and offers is the application's.
//
// Each side names the other's origin when it posts and checks it when it receives; neither uses
// a wildcard, and no message carries a secret. Navigation itself goes through supported plugin
// interfaces (a contributed screen and its `navigation` prop, and the public SDK for the checks).
//
// UNSUPPORTED Paseo behaviour this file relies on: `message` events and `parent.postMessage`
// being available to plugin code; `location.ancestorOrigins` and `document.referrer` naming the
// page that frames the app; the text "not found" in the SDK's error for a missing agent; and
// Paseo's web UI letting itself be framed at all (it sends no frame-ancestors restriction).

export const OPEN_SCREEN_ID = "open";

/**
 * What this plugin can do for the dashboard that frames it: show an agent on request and answer
 * for it, answer a ping, take the page mode, report `shown` only when the chat is displayed,
 * tell when the application was asked to navigate, when it is on the agent's chat, and when
 * it shows there that the host could not load the agent; and the tray's part (client/pick.ts):
 * offer and post chat text picks, copy on highlight, report the message box and reserve the
 * tray's height above it; and tell which chat it shows (`showing`).
 */
export const SHOWING_ABILITY = "showing";
export const PLUGIN_ABILITIES = ["open-agent", "ping", "page", "shown-on-display", "navigated", "on-chat", "load-failed", PICK_ABILITY, SHOWING_ABILITY];
/** After a DOM batch, how long the shown chat waits before it is read again (once per window). */
export const SHOWING_SETTLE_MS = 250;

export interface EmbedEntry {
  dashboardOrigin: string;
  frameBaseUrl: string;
}

/** What the bridge uses of the plugin's client context (a `PluginClientContext` satisfies it). */
export interface BridgeClient extends HierarchyClient {
  paseo: HierarchyClient["paseo"] & {
    agents: HierarchyClient["paseo"]["agents"] & {
      ref(agentId: string): {
        refresh(): Promise<unknown>;
        readonly archivedAt: unknown;
        readonly workspaceId: string | null;
      };
    };
    workspaces: HierarchyClient["paseo"]["workspaces"] & { ref(workspaceId: string): { refresh(): Promise<unknown> } };
  };
  openScreen(input: { screenId: string; params?: Record<string, string> }): void;
}

function originOf(value: string): string | null {
  try {
    return new URL(value).origin;
  } catch {
    return null;
  }
}

/**
 * The origin of the page that frames this one: `null` at top level (a standalone tab),
 * `undefined` when the page is framed and nothing says by whom.
 *
 * `carriedParent` is the origin the page verified before this plugin reloaded it. It is used
 * only when the page is framed and the browser names no parent (no `ancestorOrigins`, and a
 * referrer that after the reload is the page's own origin). It is a candidate like the others:
 * the caller still checks it against the embed list on every load.
 */
export function framingOrigin(
  page: PluginPage,
  carriedParent: string | null,
): string | null | undefined {
  let framed = true;
  try {
    framed = page.window.parent !== page.window;
  } catch {
    // A parent that cannot even be compared is still a parent.
  }
  if (!framed) return null;
  const ancestors = page.location.ancestorOrigins;
  if (ancestors && ancestors.length > 0) return ancestors[0];
  const referrer = page.document.referrer ? originOf(page.document.referrer) : null;
  if (referrer && referrer !== page.location.origin) return referrer;
  return carriedParent ?? undefined;
}

/** Whether the embed list pairs this parent origin with the origin this page is served from. */
export function isListedParent(
  embed: readonly EmbedEntry[],
  parentOrigin: string,
  ownOrigin: string,
): boolean {
  return embed.some(
    (entry) =>
      originOf(entry.dashboardOrigin) === parentOrigin && originOf(entry.frameBaseUrl) === ownOrigin,
  );
}

/** Only the listed parent itself: no other origin, and no other window of that origin. */
export function isParentMessage(
  event: { origin: string; source: unknown },
  parentOrigin: string,
  parentWindow: unknown,
): boolean {
  return event.origin === parentOrigin && event.source === parentWindow;
}

function errorText(error: unknown): string {
  return String((error as { message?: unknown } | null)?.message ?? error);
}

const LAYOUT_STATE_KEY = "workspace-layout-state";
const PANE_TESTID_PREFIX = "workspace-pane-";
const TAB_TESTID_PREFIX = "workspace-tab-";
const DESKTOP_TABS_SELECTOR = '[data-testid^="workspace-tab-"][aria-selected]';
const CHAT_SCROLL_SELECTOR = '[id^="agent-chat-scroll-"], [data-testid^="agent-chat-scroll-"]';
const AGENT_LOADING_SELECTOR = '[id="agent-loading"], [data-testid="agent-loading"]';
const AGENT_NOT_FOUND_SELECTOR = '[id="agent-not-found"], [data-testid="agent-not-found"]';
const AGENT_LOAD_ERROR_SELECTOR = '[id="agent-load-error"], [data-testid="agent-load-error"]';

interface DomRoot {
  querySelectorAll(selector: string): Iterable<unknown>;
}

interface DomElementLike {
  isConnected?: unknown;
  getAttribute?(name: string): unknown;
  getBoundingClientRect?(): { width?: unknown; height?: unknown };
  checkVisibility?(): unknown;
  querySelectorAll?(selector: string): Iterable<unknown>;
}

interface FocusedPane {
  paneId: string;
  focusedTabId: string | null;
  paneIds: Set<string>;
}

type PaneScopeReason = "pane-not-found" | "ambiguous-panes" | "scope-read-failed";

interface PaneScope {
  wrapped: boolean;
  root: DomRoot | null;
  reason?: PaneScopeReason;
}

type DisplayWaitReason = "no-focused-pane" | PaneScopeReason | "tab-disagrees";

interface PendingDisplay {
  agentId: string;
  workspaceId: string | null;
  sourceAgentId?: string;
  generation: number;
  onChatTold?: boolean;
  cachedPane?: { paneId: string; element: DomRoot & DomElementLike };
  loggedReasons: Set<DisplayWaitReason>;
}

function isVisibleElement(node: unknown): boolean {
  if (typeof node !== "object" || node === null) return false;
  const element = node as DomElementLike;
  if (typeof element.getBoundingClientRect !== "function") return false;
  const bounds = element.getBoundingClientRect();
  if (typeof bounds?.width !== "number" || typeof bounds?.height !== "number") return false;
  if (bounds.width <= 0 || bounds.height <= 0) return false;
  if (typeof element.checkVisibility === "function" && !element.checkVisibility()) return false;
  return true;
}

function firstVisible(root: DomRoot, selector: string): unknown {
  for (const node of root.querySelectorAll(selector)) {
    if (isVisibleElement(node)) return node;
  }
  return null;
}

/**
 * A visibly mounted agent chat with no loading/not-found pane inside `root`. Identity comes
 * from the shared sign below; this probe only says a chat screen is mounted in scope.
 *
 * Scroll-root prefix (`agent-chat-scroll-`):
 * - @getpaseo/server 0.16.2 live-agent measurement (2026-10-09): web runtime renders
 *   `id="agent-chat-scroll-web-dom-scroll"` (960x512 visible) while the bundle carried the
 *   native literal (`agent-chat-scroll-native-virtualized`).
 * - @getpaseo/server 0.17.4 package and source inspection (index-54a011df700dffe27d37d223755d8af1.js):
 *   native virtualized `LegendList` sets `testID: "agent-chat-scroll"` (@22823660), whereas the
 *   web DOM renderer sets `id: "agent-chat-scroll-"` + `"web-dom-virtualized"` / `"web-dom-scroll"`
 *   (@23023548), inline inside `WorkspacePanelHost` (no portal).
 */
function agentChatVisible(root: DomRoot): boolean {
  if (firstVisible(root, CHAT_SCROLL_SELECTOR) === null) return false;
  return firstVisible(root, AGENT_LOADING_SELECTOR) === null &&
    firstVisible(root, AGENT_NOT_FOUND_SELECTOR) === null;
}

/**
 * Tab-strip agreement inside `root`.
 *
 * @getpaseo/server 0.17.4 package and source inspection (index-54a011df700dffe27d37d223755d8af1.js,
 * `WorkspaceDesktopTabsRow` @21919098–21919821): every desktop tab renders
 * `testID: "workspace-tab-" + tabId`, `accessibilityRole: "button"`, and boolean `aria-selected`
 * (`"true"` / `"false"`), whereas the compact `workspace-tab-switcher-trigger` (@22428160) carries
 * no `aria-selected`.
 *
 * - Zero visible desktop tabs inside `root` (compact switcher): returns `true` so stored focus
 *   decides alone.
 * - One or more visible desktop tabs inside `root`: requires exact count 1 with
 *   `aria-selected === "true"` AND `data-testid === "workspace-tab-agent_" + agentId`. This
 *   catches wrong-agent tabs, terminal-only lag, unselected deselection gaps, and flat-DOM
 *   multi-selected-tab ambiguity in one rule.
 * - Note: positive bounds + `checkVisibility()` + `aria-selected` checks DOM attribute and
 *   visibility state, not horizontal scroll-clip containment inside a scrollable tab strip.
 */
function paneSelectionAgrees(root: DomRoot, agentId: string): boolean {
  try {
    const expectedTestId = `${TAB_TESTID_PREFIX}agent_${agentId}`;
    let visibleTabCount = 0;
    let selectedCount = 0;
    let selectedMatches = false;
    for (const node of root.querySelectorAll(DESKTOP_TABS_SELECTOR)) {
      if (!isVisibleElement(node)) continue;
      visibleTabCount += 1;
      const element = node as DomElementLike;
      if (typeof element.getAttribute !== "function") return false;
      if (element.getAttribute("aria-selected") === "true") {
        selectedCount += 1;
        if (element.getAttribute("data-testid") === expectedTestId) selectedMatches = true;
      }
    }
    if (visibleTabCount === 0) return true;
    return selectedCount === 1 && selectedMatches;
  } catch {
    return false;
  }
}

/**
 * The application's own pane for a host that could not load the agent, with its own Retry
 * (`agent-load-error`, @getpaseo/server 0.16.2 and 0.11.0-beta.2 to 0.12.0; @getpaseo/server
 * 0.17.4 package and source inspection: inline inside `WorkspacePanelHost`, no portal;
 * unsupported, read only, like the loading and not-found markers).
 */
function loadFailedIn(root: DomRoot): boolean {
  try {
    return firstVisible(root, AGENT_LOAD_ERROR_SELECTOR) !== null;
  } catch {
    return false;
  }
}

/** The application's own pane for an agent it does not know (`agent-not-found`; read only). */
function notFoundIn(root: DomRoot): boolean {
  try {
    return firstVisible(root, AGENT_NOT_FOUND_SELECTOR) !== null;
  } catch {
    return false;
  }
}

function panesOf(node: unknown, into: Array<Record<string, unknown>>): void {
  if (typeof node !== "object" || node === null) return;
  const record = node as Record<string, unknown>;
  if (record.kind === "pane") {
    if (typeof record.pane === "object" && record.pane !== null) into.push(record.pane as Record<string, unknown>);
    return;
  }
  if (record.kind === "group") {
    const group = record.group;
    if (typeof group === "object" && group !== null) {
      const children = (group as Record<string, unknown>).children;
      if (Array.isArray(children)) for (const child of children) panesOf(child, into);
    }
  }
}

function agentIdFromTab(tabId: string | null): string | null {
  return typeof tabId === "string" && tabId.startsWith("agent_") && tabId.length > "agent_".length
    ? tabId.slice("agent_".length)
    : null;
}

/**
 * The shared display sign, one for both single-pane and split-pane layouts: the frame's route
 * names the workspace as exact path segments `/h/<server>/workspace/<workspaceId>`, the
 * application's stored tab layout under the exact key `<server>:<workspaceId>` names a
 * non-hidden focused pane, and when split-pane wrappers exist the display checks scope strictly
 * to the single visible `workspace-pane-${focusedPaneId}` container. Same class as
 * client/selection.ts and client/look.ts: pinned, unsupported, read-only, fail-closed.
 * It only reads; it writes nothing into the application's storage and calls nothing of
 * the application.
 *
 * @getpaseo/server 0.16.2, web build index-3d51f4c450eeff5bd838a646e9c611f2.js (package and
 * source inspection): the agent route is `/h/<server>/workspace/<workspace>` with the agent
 * named in the query (`?open=agent:<agent id>`; the value must carry the `agent:` intent and a
 * bare id is rejected); the app persists its tab store under the localStorage name
 * `workspace-layout-state` as `{ state, version }`, with
 * `state.layoutByWorkspace[<serverId>:<workspaceId>]` holding `focusedPaneId` and a tree of
 * `{ kind: "group", group: { children } }` / `{ kind: "pane", pane }` nodes, each pane with
 * `id`, `tabIds`, `focusedTabId` and optional `hidden`. An agent's tab id is
 * `agent_<agent id>` (buildDeterministicWorkspaceTabId), the same identity the wide strip
 * shows as `workspace-tab-agent_<id>`. Comparisons are exact: route path segments, never a
 * search of the whole address (a workspace id in the query names nothing); the whole stored
 * key, never its ending (another server's key never matches).
 *
 * @getpaseo/server 0.17.4, web build index-54a011df700dffe27d37d223755d8af1.js (package and
 * source inspection): `SplitContainer` (@22433753) reads `layout` from `useWorkspaceLayoutStore`
 * (`workspace-layout-state`), passes `focusedPaneId`, and renders each `SplitPaneView` (@22441983)
 * with template literal `testID = "workspace-pane-" + p.id` (@22447964, `collapsable: false`),
 * wrapping both `AdaptiveWorkspaceChrome` / `WorkspaceDesktopTabsRow` and `WorkspacePanelHost`
 * (@22450450, inline `agent-loading`, `agent-not-found`, `agent-load-error`, and scroll root,
 * no portals). `RetainedPanel` (@2770184) keeps inactive cached workspaces and inactive tabs
 * mounted with `display: "none"`, so visibility filtering excludes them cleanly. The non-split /
 * compact shell renders without `workspace-pane-*` wrappers.
 *
 * NATIVE MEASUREMENT 2026-10-09 (@getpaseo/server 0.16.2, sandbox ar-l121-witness, real
 * Chromium, no live roles): the state lies in the page's localStorage under
 * `workspace-layout-state` (absent before the workspace is entered); a tab creation flips the
 * new tab to focused and a manual tab change flips `focusedTabId` to it, both stored within
 * ~0.15 s and visible in the strip (`workspace-tab-terminal_<terminalId>`, `aria-selected`);
 * below the desktop breakpoint the strip is replaced by `workspace-tab-switcher-trigger`
 * ("Switch tabs (N open)") with per-tab options naming the full stored tab ids and a check on
 * the focused one; closing a tab falls the focus back and renames the trigger count; shell exit
 * removes its tab with `focusedTabId` null on the empty pane; focus survives a reload. All focus
 * changes funnel through the one store reducer with a no-dangling-focus normalizer. Two agents
 * of one workspace were not opened (needs live roles): agent tabs were verified statically
 * (`agent_<id>`, same funnel), not clicked.
 *
 * LIVE-AGENT MEASUREMENT 2026-10-09 (@getpaseo/server 0.16.2, FINAL sandbox ar-l121-witness,
 * scripted Chromium, stopped agents, real bridge context): opening a stopped agent's deep link
 * settles with the strip showing `workspace-tab-agent_<full agent uuid>` `aria-selected="true"`
 * 160x28 visible, the other agent's tab `aria-selected="false"`, ten visible `assistant-message`
 * nodes, one `agent-chat-scroll-web-dom-scroll` 960x512 visible, and no `agent-loading` /
 * `agent-not-found` node once settled (a loading skeleton appears transiently mid-render). The
 * bundle carries only the native scroll literal (`agent-chat-scroll-native-virtualized`); the
 * web runtime constructs the `agent-chat-scroll-web-dom-scroll` variant, so the probe matches
 * the shared `agent-chat-scroll-` prefix on id or test id. The store key is exactly
 * `<server>:<workspace>` with the opened agent as the shown pane's focused tab.
 *
 * Compact identity reliance (bundle names unstable): the compact sheet's row select and the
 * wide strip's tab click call one layout-store focus function with (workspace key, tab id);
 * opening an agent ends in the same function; the trigger's shown tab derives from the stored
 * layout's focused pane. Wide manual switches flip focusedTabId within ~0.15 s; compact
 * close-driven flips flip it the same way; sheet-row selects and agent tabs share the funnel
 * without a clicked observation here. Where the compact trigger replaces the strip there is
 * no selected tab to contradict, and the stored focus decides alone.
 *
 * UNSUPPORTED application behaviour this relies on: the storage name, the `{state,version}`
 * envelope, the `<serverId>:<workspaceId>` key, the pane tree with `focusedPaneId` /
 * `focusedTabId`, the `workspace-pane-${paneId}` wrapper test id, the `agent_<id>` tab id, the
 * `workspace-tab-*` strip test id with `aria-selected`, the `agent-chat-scroll-` scroll root,
 * the loading/not-found/load-error markers, and the `/h/<server>/workspace/<id>` route. Any of
 * it absent, unparsable, of another shape, without the workspace, or with another focused or
 * selected tab: no confirmation, never a fall back to "some chat is visible".
 */
function readFocusedPane(page: PluginPage, expectedWorkspaceId?: string | null): FocusedPane | null {
  try {
    // Route path segments only: the query and hash name nothing. A workspace id that
    // appears only in `?next=` (or anywhere but the route) never satisfies.
    const pathname = page.location?.pathname;
    if (typeof pathname !== "string") return null;
    const segments = pathname.split("/");
    // ["", "h", "<server>", "workspace", "<workspace>", ...]
    if (segments.length < 5 || segments[1] !== "h" || segments[3] !== "workspace") return null;
    const server = segments[2];
    const workspace = segments[4];
    if (!server || !workspace) return null;
    if (expectedWorkspaceId !== undefined && (!expectedWorkspaceId || workspace !== expectedWorkspaceId)) return null;
    const raw = page.localStorage.getItem(LAYOUT_STATE_KEY);
    if (typeof raw !== "string") return null;
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null) return null;
    const state = (parsed as Record<string, unknown>).state;
    if (typeof state !== "object" || state === null) return null;
    const layouts = (state as Record<string, unknown>).layoutByWorkspace;
    if (typeof layouts !== "object" || layouts === null) return null;
    // The whole key, never its ending: another server's workspace never matches.
    const layout = (layouts as Record<string, unknown>)[`${server}:${workspace}`];
    if (typeof layout !== "object" || layout === null) return null;
    const focusedPaneId = (layout as Record<string, unknown>).focusedPaneId;
    if (typeof focusedPaneId !== "string" || focusedPaneId === "") return null;
    const panes: Array<Record<string, unknown>> = [];
    panesOf((layout as Record<string, unknown>).root, panes);
    const paneIds = new Set<string>();
    for (const pane of panes) {
      if (typeof pane.id === "string" && pane.id !== "") paneIds.add(pane.id);
    }
    const shown = panes.find((pane) => pane.id === focusedPaneId);
    if (!shown || shown.hidden === true) return null;
    const focusedTabId = typeof shown.focusedTabId === "string" ? shown.focusedTabId : null;
    return { paneId: focusedPaneId, focusedTabId, paneIds };
  } catch {
    return null;
  }
}

/**
 * Resolve the DOM scope strictly against layout `paneIds`: only visible elements whose exact
 * `data-testid` equals `workspace-pane-${id}` for an `id` in `paneIds` count as pane wrappers
 * (no raw CSS selector interpolation and no mistaking arbitrary `workspace-pane-*` chrome for a
 * real pane). When any visible real pane wrapper exists (`wrapped: true`), require exact count
 * 1 for `workspace-pane-${paneId}`; 0 or >1 matches fail closed. When none exist (`wrapped:
 * false`), return `documentRoot` so compact/non-split shells and flat DOM preserve document-wide
 * strictness.
 */
function resolvePaneScope(
  documentRoot: DomRoot,
  paneId: string,
  paneIds: ReadonlySet<string>,
): PaneScope {
  try {
    const targetTestId = `${PANE_TESTID_PREFIX}${paneId}`;
    let wrapped = false;
    let match: DomRoot | null = null;
    let matchCount = 0;
    for (const node of documentRoot.querySelectorAll(`[data-testid^="${PANE_TESTID_PREFIX}"]`)) {
      if (typeof node !== "object" || node === null) continue;
      const element = node as DomElementLike;
      if (typeof element.getAttribute !== "function") continue;
      const testId = element.getAttribute("data-testid");
      if (typeof testId !== "string" || !testId.startsWith(PANE_TESTID_PREFIX)) continue;
      const id = testId.slice(PANE_TESTID_PREFIX.length);
      if (!paneIds.has(id) || !isVisibleElement(node)) continue;
      wrapped = true;
      if (testId === targetTestId) {
        matchCount += 1;
        if (matchCount === 1 && typeof element.querySelectorAll === "function") {
          match = element as DomRoot;
        }
      }
    }
    if (!wrapped) return { wrapped: false, root: documentRoot };
    if (matchCount === 0) return { wrapped: true, root: null, reason: "pane-not-found" };
    if (matchCount > 1 || match === null) return { wrapped: true, root: null, reason: "ambiguous-panes" };
    return { wrapped: true, root: match };
  } catch {
    return { wrapped: true, root: null, reason: "scope-read-failed" };
  }
}

/** Start answering the listed parent. Returns the function that stops it. */
export function installBridge(
  client: BridgeClient,
  page: PluginPage,
  parentOrigin: string,
): () => void {
  let live = true;
  let openGeneration = 0;
  let stopSidebar: (() => void) | undefined;
  const pageMode = (mode: "document" | "chats") => {
    setEmbedPageMode(page, mode);
    if (mode === "document" && !stopSidebar) stopSidebar = documentSidebar(page);
    else if (mode === "chats" && stopSidebar) { stopSidebar(); stopSidebar = undefined; }
  };
  if (isDocumentPage(page)) pageMode("document");
  // What the framing dashboard said it can do; empty until it says so, and for one that never does.
  let dashboardAbilities: string[] = [];
  let knownAgents = new Map<string, { parentAgentId: string | null }>();
  let selectedCandidates: string[] = [];
  let lastSelection = "";
  /**
   * Display evidence for the one unanswered open. The shared sign below is satisfied only by
   * the request's own agent named in the frame's route and stored tab state with a visibly
   * mounted chat, so another agent's screen or an Opening screen never satisfies it — while
   * a display that already shows the requested agent confirms at once.
   */
  let pendingDisplay: PendingDisplay | null = null;
  const send = (payload: Record<string, unknown>) => {
    if (!live) return;
    page.window.parent.postMessage({ source: PLUGIN_ID, ...payload }, parentOrigin);
  };
  const publishSelection = () => {
    const agentIds = selectedCandidates.filter((id) => knownAgents.has(id));
    const value = JSON.stringify(agentIds);
    if (value === lastSelection) return;
    lastSelection = value;
    send({ type: "selection", agentIds });
    confirmDisplay();
  };
  /**
   * The stored layout may be written after the last DOM change of the display, so the wait
   * is re-observed on a timer as well as on DOM batches. The timer runs only while one
   * request waits and ends with it: it is armed when the wait is set, and clearing the wait
   * always stops it. (The page's storage-write notice is not used: client/load.ts already
   * owns its one listener.)
   */
  let displayTimer: unknown = null;
  const stopDisplayTimer = () => {
    if (displayTimer === null) return;
    try {
      page.window.clearInterval(displayTimer as number);
    } catch {
      // Observing must never break the bridge's teardown.
    }
    displayTimer = null;
  };
  const clearPending = () => { pendingDisplay = null; stopDisplayTimer(); };
  const armDisplayTimer = () => {
    stopDisplayTimer();
    try {
      displayTimer = page.window.setInterval(() => {
        if (!live) { stopDisplayTimer(); return; }
        confirmDisplay();
      }, 250);
    } catch {
      displayTimer = null;
    }
  };
  const noteDisplayWait = (
    pending: PendingDisplay,
    reason: DisplayWaitReason,
    detail: Record<string, unknown>,
  ) => {
    if (pending.loggedReasons.has(reason)) return;
    pending.loggedReasons.add(reason);
    if (typeof console !== "undefined" && typeof console.debug === "function") {
      console.debug("agents-remember display confirmation waiting", {
        generation: pending.generation,
        agentId: pending.agentId,
        workspaceId: pending.workspaceId,
        reason,
        ...detail,
      });
    }
  };
  const resolvePendingScope = (
    pending: PendingDisplay,
    focused: FocusedPane,
  ): { scope: PaneScope; fromCache: boolean } => {
    const cached = pending.cachedPane;
    if (
      cached &&
      cached.paneId === focused.paneId &&
      cached.element.isConnected === true &&
      cached.element.getAttribute?.("data-testid") === `${PANE_TESTID_PREFIX}${focused.paneId}` &&
      isVisibleElement(cached.element)
    ) {
      return { scope: { wrapped: true, root: cached.element }, fromCache: true };
    }
    pending.cachedPane = undefined;
    const scope = resolvePaneScope(page.document, focused.paneId, focused.paneIds);
    if (scope.wrapped && scope.root !== null) {
      pending.cachedPane = { paneId: focused.paneId, element: scope.root as DomRoot & DomElementLike };
    }
    return { scope, fromCache: false };
  };
  const reconfirmCachedScope = (
    pending: PendingDisplay,
    focused: FocusedPane,
    cachedRoot: DomRoot,
  ): DomRoot | null => {
    const fresh = resolvePaneScope(page.document, focused.paneId, focused.paneIds);
    pending.cachedPane = fresh.wrapped && fresh.root !== null
      ? { paneId: focused.paneId, element: fresh.root as DomRoot & DomElementLike }
      : undefined;
    if (fresh.root === null) {
      noteDisplayWait(pending, fresh.reason ?? "pane-not-found", { focusedPaneId: focused.paneId });
      return null;
    }
    if (fresh.root !== cachedRoot && !paneSelectionAgrees(fresh.root, pending.agentId)) {
      noteDisplayWait(pending, "tab-disagrees", { focusedPaneId: focused.paneId, wrapped: fresh.wrapped });
      return null;
    }
    return fresh.root;
  };
  const chatDrawn = (root: DomRoot): boolean => {
    try {
      return agentChatVisible(root);
    } catch {
      return false;
    }
  };
  /**
   * The published selection surface is intentionally left as plural visible tabs: an unknown
   * compact selection stays unknown there. Display identity below reads focused-pane scope
   * when pane wrappers exist, and falls back to document-wide observation when no pane wrapper
   * is mounted or no stored layout exists yet.
   */
  const observeDisplay = ():
    | { wrapped: true; agentId: string | null; root: DomRoot | null }
    | { wrapped: false; focusedTabId: string | null } => {
    const focused = readFocusedPane(page);
    if (focused === null) return { wrapped: false, focusedTabId: null };
    const scope = resolvePaneScope(page.document, focused.paneId, focused.paneIds);
    if (!scope.wrapped) return { wrapped: false, focusedTabId: focused.focusedTabId };
    if (scope.root === null) return { wrapped: true, agentId: null, root: null };
    const agentId = agentIdFromTab(focused.focusedTabId);
    if (agentId === null || !paneSelectionAgrees(scope.root, agentId)) {
      return { wrapped: true, agentId: null, root: scope.root };
    }
    return { wrapped: true, agentId, root: scope.root };
  };
  const unwrappedVisibleChatAgent = (focusedTabId: string | null): string | null => {
    const visible = readSelectedChats(page);
    if (visible.length === 1) return visible[0];
    const focused = agentIdFromTab(focusedTabId);
    if (visible.length === 0) return focused;
    return focused !== null && visible.includes(focused) ? focused : null;
  };
  /**
   * The agent of the chat the frame shows, for a text pick's provenance (client/pick.ts): when
   * pane wrappers exist, strictly the focused pane's agreed agent (never inheriting a wide
   * sibling over a compact focused pane or focused terminal); without wrappers, the single
   * visible selected agent tab or stored focus. Anything else is unknown (`null`), never a guess.
   */
  const visibleChatAgent = (): string | null => {
    const observed = observeDisplay();
    return observed.wrapped ? observed.agentId : unwrappedVisibleChatAgent(observed.focusedTabId);
  };
  /**
   * The chat the frame shows, for `showing`: the agent `visibleChatAgent` names, checked for
   * not-found or load-error inside the focused pane (when wrapped) or document (when unwrapped).
   * `null` where it names no agent (another screen, a terminal tab, missing/ambiguous pane, tab
   * disagreement) or the scoped screen shows not-found or load-error.
   */
  const shownChat = (): string | null => {
    const observed = observeDisplay();
    if (observed.wrapped) {
      if (observed.agentId === null || observed.root === null) return null;
      return notFoundIn(observed.root) || loadFailedIn(observed.root) ? null : observed.agentId;
    }
    return notFoundIn(page.document) || loadFailedIn(page.document)
      ? null
      : unwrappedVisibleChatAgent(observed.focusedTabId);
  };
  let toldShowing: string | null | undefined = undefined;
  let showingTimer: unknown = null;
  const readsShowing = () => live && dashboardAbilities.includes(SHOWING_ABILITY);
  const tellShowing = () => {
    if (!readsShowing()) return;
    const agentId = shownChat();
    if (agentId === toldShowing) return;
    toldShowing = agentId;
    post({ type: "showing", agentId });
  };
  const stopShowingTimer = () => {
    if (showingTimer === null) return;
    try {
      page.window.clearTimeout(showingTimer);
    } catch {
      // Observing must never break the bridge's teardown.
    }
    showingTimer = null;
  };
  /**
   * A DOM batch: read the shown chat again once the window has passed, so a burst of batches
   * (a streaming reply) costs one read per window, and a stored focus written just after the
   * batch is seen. Without a timer it is read at once.
   */
  const noteShowing = () => {
    if (!readsShowing() || showingTimer !== null) return;
    try {
      showingTimer = page.window.setTimeout(() => {
        showingTimer = null;
        tellShowing();
      }, SHOWING_SETTLE_MS);
    } catch {
      showingTimer = null;
      tellShowing();
    }
  };
  /**
   * `shown` means the shared sign is satisfied for this request: the frame's route names the
   * request's workspace as exact path segments, the stored layout under the exact key names
   * the request's agent as the shown pane's focused tab, within the focused pane (or
   * document-wide when no pane wrapper exists) the visible desktop tab strip agrees, and an
   * agent chat is visibly mounted with no loading or not-found pane. A display that already
   * satisfies the request confirms at once, on any observation. A newer request, a stopped
   * bridge, or a changed parent relation drops the wait, and the dashboard's deadline ends it.
   * Where all but the mounted chat holds, a dashboard that reads it is told once that the
   * application is on the agent's chat; and where the application shows there that the host
   * could not load the agent, it is told that instead of `shown`, and the wait ends.
   */
  const confirmDisplay = () => {
    const pending = pendingDisplay;
    if (!pending || !live || pending.generation !== openGeneration) { clearPending(); return; }
    if (pending.sourceAgentId && (selectedCandidates.includes(pending.sourceAgentId) === false ||
        knownAgents.get(pending.sourceAgentId)?.parentAgentId !== pending.agentId)) {
      clearPending();
      return;
    }
    const focused = readFocusedPane(page, pending.workspaceId);
    if (!focused || focused.focusedTabId !== `agent_${pending.agentId}`) {
      noteDisplayWait(pending, "no-focused-pane", {
        focusedPaneId: focused?.paneId ?? null,
        focusedTabId: focused?.focusedTabId ?? null,
      });
      return;
    }
    const resolved = resolvePendingScope(pending, focused);
    const scope = resolved.scope;
    if (scope.root === null) {
      noteDisplayWait(pending, scope.reason ?? "pane-not-found", { focusedPaneId: focused.paneId });
      return;
    }
    if (!paneSelectionAgrees(scope.root, pending.agentId)) {
      noteDisplayWait(pending, "tab-disagrees", { focusedPaneId: focused.paneId, wrapped: scope.wrapped });
      return;
    }
    const wantsOnChat = !pending.onChatTold && !pending.sourceAgentId && dashboardAbilities.includes("on-chat");
    const wantsLoadFailed = !pending.sourceAgentId && dashboardAbilities.includes("load-failed") && loadFailedIn(scope.root);
    const wantsShown = !wantsLoadFailed && chatDrawn(scope.root);
    if (!wantsOnChat && !wantsLoadFailed && !wantsShown) return;
    const activeRoot = resolved.fromCache ? reconfirmCachedScope(pending, focused, scope.root) : scope.root;
    if (activeRoot === null) return;
    if (!pending.onChatTold && !pending.sourceAgentId && dashboardAbilities.includes("on-chat")) {
      pending.onChatTold = true;
      post({ type: "on-chat", agentId: pending.agentId });
    }
    if (!pending.sourceAgentId && dashboardAbilities.includes("load-failed") && loadFailedIn(activeRoot)) {
      clearPending();
      post({ type: "load-failed", agentId: pending.agentId });
      return;
    }
    if (!chatDrawn(activeRoot)) return;
    clearPending();
    post({ type: "shown", agentId: pending.agentId, workspaceId: pending.workspaceId });
    tellShowing();
  };
  const post = (payload: Record<string, unknown>) => {
    send(payload);
    // A drawn chat: from now on the tray's part tells when its message box cannot be read.
    if (payload.type === "shown" && typeof payload.agentId === "string") tray.chatShown();
    if (payload.type === "hierarchy") {
      knownAgents = new Map((payload.agents as Array<{ agentId: string; parentAgentId: string | null }>).map((agent) => [agent.agentId, agent]));
      publishSelection();
    }
  };
  // The stamp makes every request a new set of screen params, so asking for what was shown last
  // navigates again after the user moved elsewhere in the app.
  const open = (params: Record<string, string>) => {
    client.openScreen({ screenId: OPEN_SCREEN_ID, params: { ...params, at: String(Date.now()) } });
  };

  const openAgent = async (agentId: string, sourceAgentId?: string) => {
    const generation = ++openGeneration;
    stopDisplayTimer();
    const currentParent = () => live && generation === openGeneration && (!sourceAgentId || (selectedCandidates.includes(sourceAgentId) && knownAgents.get(sourceAgentId)?.parentAgentId === agentId));
    const failure = (code: string, message: string) => {
      if (!live || !currentParent()) return;
      post(sourceAgentId
        ? { type: "navigation-error", context: "parent", sourceAgentId, targetAgentId: agentId, code, message }
        : { type: "error", code, agentId, message });
    };
    const agent = client.paseo.agents.ref(agentId);
    try {
      const refreshed = await agent.refresh();
      if (!live || !currentParent()) return;
      if (!refreshed) { failure("agent-not-found", "the runtime has no such agent"); return; }
      if (agent.archivedAt) { failure("agent-archived", "the agent is archived"); return; }
      // The agent alone: the application resolves its workspace from its own session. A
      // dashboard workspace that disagrees with the host record never blocks the open; the
      // reported workspace below always names where the host keeps the agent.
      open({ agentId });
      // From here the host has answered and the application draws: a dashboard that shows
      // what a slow switch waits for is told so.
      if (!sourceAgentId && dashboardAbilities.includes("navigated")) post({ type: "navigated", agentId });
    } catch (error) {
      const message = errorText(error);
      const code = /not found/i.test(message) ? "agent-not-found" : "open-failed";
      failure(code, message);
      return;
    }
    // A display that already satisfies the request confirms at once; otherwise the wait
    // stays open for a later observation — a mutation batch, a re-published selection, or
    // the timer below for a later store write.
    pendingDisplay = {
      agentId,
      workspaceId: agent.workspaceId,
      ...(sourceAgentId ? { sourceAgentId } : {}),
      generation,
      loggedReasons: new Set(),
    };
    armDisplayTimer();
    confirmDisplay();
  };

  const openWorkspace = async (workspaceId: string) => {
    const generation = ++openGeneration;
    stopDisplayTimer();
    let workspace: unknown = null;
    let failure = "the runtime has no such workspace";
    try {
      workspace = await client.paseo.workspaces.ref(workspaceId).refresh();
    } catch (error) {
      failure = errorText(error);
    }
    if (!live || generation !== openGeneration) return;
    if (!workspace) {
      post({ type: "error", code: "workspace-not-found", workspaceId, message: failure });
      return;
    }
    open({ workspaceId });
    post({ type: "shown", workspaceId });
  };

  const onMessage = (event: { origin: string; source: unknown; data: any }) => {
    if (!isParentMessage(event, parentOrigin, page.window.parent)) return;
    const message = event.data;
    if (!message || typeof message !== "object") return;
    if (message.type === "ar.page" && (message.page === "document" || message.page === "chats")) {
      pageMode(message.page);
    } else if (message.type === "ar.ping") {
      post({ type: "pong", capabilities: PLUGIN_ABILITIES });
    } else if (message.type === "ar.hello" && Array.isArray(message.capabilities)) {
      dashboardAbilities = message.capabilities.filter((ability: unknown) => typeof ability === "string");
      tray.hello(dashboardAbilities);
      // A dashboard that says hello (again) is told the chat shown now.
      toldShowing = undefined;
      tellShowing();
    } else if (message.type === "ar.tray") {
      tray.configure(message);
    } else if (message.type === "ar.tray-space") {
      tray.reserve(message);
    } else if (message.type === "ar.open" && typeof message.agentId === "string") {
      void openAgent(message.agentId);
    } else if (message.type === "ar.open" && typeof message.workspaceId === "string") {
      void openWorkspace(message.workspaceId);
    } else if (message.type === "ar.open") {
      openGeneration++;
      stopDisplayTimer();
      post({ type: "error", code: "open-failed", message: "ar.open names no agent or workspace" });
    }
  };

  // The tray's part: silent until a dashboard says in ar.hello that it reads picks.
  const tray = startTrayChannel(page, post, visibleChatAgent);
  page.window.addEventListener("message", onMessage);
  post({ type: "ready", capabilities: PLUGIN_ABILITIES });
  const stopHierarchy = startHierarchy(client, post, (sourceAgentId, parentId) => openAgent(parentId, sourceAgentId));
  const stopSelection = watchSelectedChats(page, (agentIds) => {
    selectedCandidates = agentIds;
    publishSelection();
  });
  // The observation driver: every DOM mutation batch after an open re-reads the selection
  // candidates synchronously and re-evaluates the shared sign, so confirmation never runs
  // on a set older than the observation. Scans run only while a request waits; teardown
  // disconnects.
  const stopObserving = (() => {
    try {
      const observer = new page.window.MutationObserver(() => {
        selectedCandidates = readSelectedChats(page);
        confirmDisplay();
        noteShowing();
      });
      observer.observe(page.document.documentElement, {
        subtree: true,
        childList: true,
        attributes: true,
        attributeFilter: ["aria-selected", "data-testid", "style", "class", "hidden", "aria-hidden"],
      });
      return () => observer.disconnect();
    } catch {
      return () => {};
    }
  })();

  return () => {
    live = false;
    stopDisplayTimer();
    stopShowingTimer();
    tray.stop();
    stopSidebar?.();
    stopObserving();
    stopSelection();
    stopHierarchy();
    page.window.removeEventListener("message", onMessage);
  };
}
