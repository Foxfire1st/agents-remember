import { useCallback, useEffect, useRef, useState } from "react";

import {
  boundTasklessRequest,
  isTasklessRole,
  isUncertainRoleExecution,
  readSelectedRoleRequest,
  roleOptionsScope,
  roleRequestKey,
  sameRoleDocumentScope,
  sameRoleOptionsScope,
  usesRequestReceipts,
  type RoleDocumentScope,
  type RoleExecutionReceipt,
  type RoleLaunchSelection,
  type RoleLauncherOptions,
  type RoleOptionsScope,
  type RoleTasklessActiveRequest,
  type SavedRoleCatalog,
} from "./roleLaunchModel";
import { rememberRoleDefaults } from "./launcherDefaultsMemory";
import type { DispatchResultRead } from "./roleChatDispatch";
import type { ActiveRequestsRef, ExecutionErrorState, ResultFlowState } from "./roleChatResult";

// How soon the options are read again after the backend answered that a launch is in progress.
const LAUNCH_REREAD_MS = 1500;

export interface OptionsFlowState {
  savedCatalogState: { scope: RoleOptionsScope; value: SavedRoleCatalog } | null;
  optionsState: {
    scope: RoleOptionsScope;
    value: RoleLauncherOptions;
    catalogRefresh: number;
    optionsRefresh: number;
    settingsRevision: number;
  } | null;
  optionsLoadingScope: RoleOptionsScope | null;
  optionsErrorState: { scope: RoleOptionsScope; message: string } | null;
}

export type SetExecutionState = (
  state:
    | { scope: RoleDocumentScope; value: RoleExecutionReceipt }
    | null
    | ((current: { scope: RoleDocumentScope; value: RoleExecutionReceipt } | null) =>
      | { scope: RoleDocumentScope; value: RoleExecutionReceipt }
      | null),
) => void;

// A launch holds the backend's launch lock for as long as it runs, and the options and
// result routes answer that with a mark of their own. That is no error of the selection
// shown: the launcher reads again shortly, until the launch has answered.
export function useLaunchReread(requestOptionsRefresh: () => void): {
  waitForLaunch: () => void;
} {
  const rereadTimer = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(rereadTimer.current), []);
  const waitForLaunch = useCallback(() => {
    window.clearTimeout(rereadTimer.current);
    rereadTimer.current = window.setTimeout(() => requestOptionsRefresh(), LAUNCH_REREAD_MS);
  }, [requestOptionsRefresh]);
  return { waitForLaunch };
}

function adoptBoundRequest(
  bound: boolean,
  scope: RoleDocumentScope,
  executions: RoleExecutionReceipt[],
  active: RoleTasklessActiveRequest | undefined,
  update: (scope: RoleDocumentScope, request: RoleTasklessActiveRequest | undefined) => void,
) {
  if (!bound && isTasklessRole(scope)) return active;
  const request = boundTasklessRequest(executions, active, !isTasklessRole(scope));
  if (request) update(scope, request);
  return request;
}

// A saved execution behind the active request becomes the run's receipt: pending while
// uncertain (keeping the retry selection), settled otherwise.
function adoptSavedExecution(
  writers: Pick<OptionsLoadContext, "updateActiveRequest" | "rememberExecution">,
  requestScope: RoleOptionsScope,
  activeRequest: RoleTasklessActiveRequest | undefined,
  savedExecution: RoleExecutionReceipt | undefined,
): void {
  if (!savedExecution?.requestId) return;
  const pending = isUncertainRoleExecution(savedExecution);
  writers.updateActiveRequest(
    requestScope,
    pending
      ? {
          requestId: savedExecution.requestId,
          pending: true,
          ...(activeRequest?.retryPayload ?? savedExecution.retryPayload
            ? { retryPayload: activeRequest?.retryPayload ?? savedExecution.retryPayload }
            : {}),
        }
      : { requestId: savedExecution.requestId },
  );
  writers.rememberExecution(requestScope, savedExecution);
}

// The saved execution behind the active request is adopted, then a resumed request id
// polls its result.
function adoptRequestExecutionState(
  ctx: OptionsLoadContext,
  executions: RoleExecutionReceipt[],
  settledRequestId: string | undefined,
): void {
  const { activeRequestsRef, optionsScope: requestScope } = ctx;
  const key = roleRequestKey(requestScope);
  const currentRequest = activeRequestsRef.current[key];
  // A dispatch's result already owns this request, including against an older saved receipt.
  if (currentRequest && currentRequest.requestId === settledRequestId) return;
  const activeRequest = adoptBoundRequest(
    ctx.hasBoundSelection,
    requestScope,
    executions,
    currentRequest ?? readSelectedRoleRequest(requestScope),
    ctx.updateActiveRequest,
  );
  const savedExecution = activeRequest && activeRequest.requestId !== settledRequestId
    ? executions.find((execution) => execution.requestId === activeRequest?.requestId)
    : undefined;
  adoptSavedExecution(ctx, requestScope, activeRequest, savedExecution);
  const activeRequestId = activeRequestsRef.current[key]?.requestId;
  if (activeRequestId && activeRequestId !== settledRequestId) {
    void ctx.fetchExecutionResult(requestScope, false, activeRequestId);
  }
}

function preserveActiveRequestReceipt(
  ctx: OptionsLoadContext,
  executions: RoleExecutionReceipt[],
): void {
  const { activeRequestsRef, optionsScope: requestScope } = ctx;
  const activeRequest = activeRequestsRef.current[roleRequestKey(requestScope)];
  if (!activeRequest?.requestId) return;
  const savedExecution = executions.find(
    (execution) => execution.requestId === activeRequest.requestId,
  );
  if (savedExecution) {
    adoptSavedExecution(ctx, requestScope, activeRequest, savedExecution);
  } else {
    void ctx.fetchExecutionResult(requestScope, false, activeRequest.requestId);
  }
}

// A 200 answers the launch options: the role defaults, the agent catalog, and the
// saved execution behind the active request.
function applyOptionsSuccess(
  ctx: OptionsLoadContext,
  value: RoleLauncherOptions,
  refresh: { requested: boolean; retry: boolean; settledRequestId?: string; preserveReceipt?: boolean },
): void {
  const { optionsScope: requestScope } = ctx;
  ctx.setOptionsErrorState(null);
  // The options answer's execution becomes the failure reference only — never the
  // active execution authority. A delayed options reply settling after a newer
  // Result receipt leaves that newer receipt in charge.
  if (value.execution) ctx.rememberFailureExecution(requestScope, value.execution);
  rememberRoleDefaults(requestScope, value.roleDefaults);
  ctx.setOptionsState({
    scope: requestScope,
    value,
    catalogRefresh: ctx.catalogRefresh,
    optionsRefresh: ctx.optionsRefresh,
    settingsRevision: ctx.settingsRevision,
  });
  ctx.setExecutionErrorState((current) =>
    refresh.requested || refresh.retry || !current?.sticky ? null : current,
  );
  if (usesRequestReceipts(requestScope)) {
    if (refresh.preserveReceipt) {
      preserveActiveRequestReceipt(ctx, value.executions ?? []);
    } else {
      adoptRequestExecutionState(ctx, value.executions ?? [], refresh.settledRequestId);
    }
  }
}

// A refusal is a reread mark while a launch is in progress, else an options error.
function applyOptionsRefusal(
  setOptionsErrorState: OptionsLoadContext["setOptionsErrorState"],
  waitForLaunch: () => void,
  isCurrentOptionsScope: (scope: RoleOptionsScope) => boolean,
  response: Response,
  value: { detail?: unknown; launchInProgress?: unknown },
  requestScope: RoleOptionsScope,
): void {
  if (isCurrentOptionsScope(requestScope) && value.launchInProgress === true) {
    waitForLaunch();
  } else if (isCurrentOptionsScope(requestScope)) {
    setOptionsErrorState({
      scope: requestScope,
      message: typeof value.detail === "string"
        ? "Could not load role launch options (HTTP " + response.status + "): " + value.detail
        : "Could not load role launch options (HTTP " + response.status + ").",
    });
  }
}

function failOptionsLoad(
  setOptionsErrorState: OptionsLoadContext["setOptionsErrorState"],
  isCurrentOptionsScope: (scope: RoleOptionsScope) => boolean,
  requestScope: RoleOptionsScope,
  reason: unknown,
): void {
  if (reason instanceof DOMException && reason.name === "AbortError") return;
  if (isCurrentOptionsScope(requestScope)) {
    setOptionsErrorState({
      scope: requestScope,
      message: "Could not load role launch options. Check the dashboard connection and retry.",
    });
  }
}

interface OptionsLoadContext {
  active: boolean;
  hasBoundSelection: boolean;
  selectionComplete: boolean;
  documentScope: RoleDocumentScope;
  optionsScope: RoleOptionsScope;
  // The generations answered by this metadata and receipt load.
  optionsRefresh: number;
  catalogRefresh: number;
  settingsRevision: number;
  loadGenerationRef: { current: number };
  preserveReceiptRef: { current: boolean };
  resultReadRef: { current: DispatchResultRead | undefined };
  activeRequestsRef: ActiveRequestsRef;
  waitForLaunch: () => void;
  isCurrentOptionsScope: (scope: RoleOptionsScope) => boolean;
  setOptionsLoadingScope: (scope: RoleOptionsScope | null) => void;
  setOptionsErrorState: (state: OptionsFlowState["optionsErrorState"]) => void;
  setOptionsState: (state: OptionsFlowState["optionsState"]) => void;
  setSavedCatalogState: (state: OptionsFlowState["savedCatalogState"]) => void;
  setExecutionState: SetExecutionState;
  setExecutionErrorState: ResultFlowState["setExecutionErrorState"];
  updateActiveRequest: ResultFlowState["updateActiveRequest"];
  rememberExecution: ResultFlowState["rememberExecution"];
  rememberFailureExecution: ResultFlowState["rememberExecution"];
  fetchExecutionResult: (scope: RoleDocumentScope, reportNotFound: boolean, requestId?: string) => Promise<RoleExecutionReceipt | undefined>;
  sentCatalogRefresh: { current: number };
  explicitOptionsRefresh: { current: boolean };
}

// While the fresh options request is pending, this snapshot is what the launcher offers: its
// choices are selectable and a start reads them, silently (MIK-R215); the fresh answer replaces it.
function readSavedCatalog(
  ctx: OptionsLoadContext,
  scope: RoleOptionsScope,
  signal: AbortSignal,
  pending: () => boolean,
  generation: number,
): void {
  void fetch("/api/role-launch/saved-catalog", { signal, cache: "no-store" }).then(async (response) => {
    if (!response.ok) return;
    const value = await response.json() as SavedRoleCatalog;
    if (
      pending() &&
      !signal.aborted &&
      generation === ctx.loadGenerationRef.current &&
      ctx.isCurrentOptionsScope(scope) &&
      Array.isArray(value.agents)
    ) {
      ctx.setSavedCatalogState({ scope, value });
    }
  }).catch(() => { /* No saved answer is an absent preview; the fresh request still decides. */ });
}

function settledRequestForLoad(
  resultRead: DispatchResultRead | undefined,
  retryOptions: boolean,
  refreshAgentCatalog: boolean,
  documentScope: RoleDocumentScope,
): string | undefined {
  return resultRead && !retryOptions && !refreshAgentCatalog &&
    sameRoleDocumentScope(resultRead.scope, documentScope)
    ? resultRead.requestId
    : undefined;
}

// One options load for the selected scope: the request with its catalog-refresh mark,
// the answer folded into the stores, and the abort on scope change.
function runOptionsLoad(ctx: OptionsLoadContext): () => void {
  const resultRead = ctx.resultReadRef.current;
  ctx.resultReadRef.current = undefined;
  if (!ctx.active || !ctx.selectionComplete) return () => {};
  const generation = ++ctx.loadGenerationRef.current;
  const preserveReceipt = ctx.preserveReceiptRef.current;
  ctx.preserveReceiptRef.current = false;
  const requestScope = ctx.optionsScope;
  const retryOptions = ctx.explicitOptionsRefresh.current;
  ctx.explicitOptionsRefresh.current = false;
  const refreshAgentCatalog = ctx.catalogRefresh > ctx.sentCatalogRefresh.current;
  const settledRequestId = settledRequestForLoad(
    resultRead,
    retryOptions,
    refreshAgentCatalog,
    ctx.documentScope,
  );
  const controller = new AbortController();
  let freshPending = true;
  ctx.setSavedCatalogState(null);
  readSavedCatalog(ctx, requestScope, controller.signal, () => freshPending, generation);
  const body = { ...requestScope, ...(refreshAgentCatalog ? { refreshCatalog: true } : {}) };
  ctx.setOptionsLoadingScope(requestScope);
  if (!preserveReceipt) {
    ctx.setExecutionState((current) =>
      current && sameRoleDocumentScope(current.scope, ctx.documentScope) &&
        (settledRequestId === undefined || current.value.requestId !== settledRequestId)
        ? null : current,
    );
  }
  const isStale = () => controller.signal.aborted || generation !== ctx.loadGenerationRef.current;
  void fetch("/api/role-launch/options", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal: controller.signal,
  }).then(async (response) => {
    if (isStale()) return;
    if (!response.ok) {
      const value = (await response.json().catch(() => ({}))) as { detail?: unknown; launchInProgress?: unknown };
      if (isStale()) return;
      if (ctx.isCurrentOptionsScope(requestScope)) ctx.setOptionsState(null);
      applyOptionsRefusal(ctx.setOptionsErrorState, ctx.waitForLaunch, ctx.isCurrentOptionsScope, response, value, requestScope);
      return;
    }
    const value = (await response.json()) as RoleLauncherOptions;
    if (isStale() || !ctx.isCurrentOptionsScope(requestScope)) return;
    if (refreshAgentCatalog) ctx.sentCatalogRefresh.current = ctx.catalogRefresh;
    applyOptionsSuccess(ctx, value, {
      requested: refreshAgentCatalog,
      retry: retryOptions,
      settledRequestId,
      preserveReceipt,
    });
  }).catch((reason: unknown) => {
    if (isStale()) return;
    if (!(reason instanceof DOMException && reason.name === "AbortError") && ctx.isCurrentOptionsScope(requestScope)) ctx.setOptionsState(null);
    failOptionsLoad(ctx.setOptionsErrorState, ctx.isCurrentOptionsScope, requestScope, reason);
  }).finally(() => {
    freshPending = false;
    if (!isStale() && ctx.isCurrentOptionsScope(requestScope)) {
      ctx.setSavedCatalogState(null);
      ctx.setOptionsLoadingScope(null);
    }
  });
  return () => { freshPending = false; controller.abort(); };
}

export type { ExecutionErrorState };

// The current response and its loading/error scopes; saved catalog parts are owned by the server.
function useOptionsStores(): OptionsFlowState & {
  setOptionsState: OptionsLoadContext["setOptionsState"];
  setSavedCatalogState: OptionsLoadContext["setSavedCatalogState"];
  setOptionsLoadingScope: (scope: RoleOptionsScope | null) => void;
  setOptionsErrorState: OptionsLoadContext["setOptionsErrorState"];
  sentCatalogRefresh: { current: number };
  explicitOptionsRefresh: { current: boolean };
  requestCatalogRefresh: (bump: () => void) => void;
  requestExplicitOptionsRefresh: (bump: () => void) => void;
} {
  const [savedCatalogState, setSavedCatalogState] = useState<OptionsFlowState["savedCatalogState"]>(null);
  const [optionsState, setOptionsState] = useState<OptionsFlowState["optionsState"]>(null);
  const [optionsLoadingScope, setOptionsLoadingScope] = useState<RoleOptionsScope | null>(null);
  const [optionsErrorState, setOptionsErrorState] = useState<OptionsFlowState["optionsErrorState"]>(null);
  const sentCatalogRefresh = useRef(0);
  const explicitOptionsRefresh = useRef(false);
  return {
    optionsState,
    savedCatalogState,
    optionsLoadingScope,
    optionsErrorState,
    setOptionsState,
    setSavedCatalogState,
    setOptionsLoadingScope,
    setOptionsErrorState,
    sentCatalogRefresh,
    explicitOptionsRefresh,
    requestCatalogRefresh: (bump: () => void) => {
      bump();
    },
    requestExplicitOptionsRefresh: (bump: () => void) => {
      explicitOptionsRefresh.current = true;
      bump();
    },
  };
}

export interface RoleChatOptionsLoaderArgs {
  active: boolean;
  boundSelection: RoleLaunchSelection | undefined;
  selectionComplete: boolean;
  documentScope: RoleDocumentScope;
  optionsScope: RoleOptionsScope;
  optionsRefresh: number;
  catalogRefresh: number;
  settingsRevision?: number;
  resultReadRef: { current: DispatchResultRead | undefined };
  bumpOptionsRefresh: () => void;
  bumpCatalogRefresh: () => void;
  currentSelectionRef: { current: RoleLaunchSelection };
  activeRequestsRef: ActiveRequestsRef;
  waitForLaunch: () => void;
  setExecutionState: SetExecutionState;
  setExecutionErrorState: ResultFlowState["setExecutionErrorState"];
  updateActiveRequest: ResultFlowState["updateActiveRequest"];
  rememberExecution: ResultFlowState["rememberExecution"];
  rememberFailureExecution: ResultFlowState["rememberExecution"];
  fetchExecutionResult: (scope: RoleDocumentScope, reportNotFound: boolean, requestId?: string) => Promise<RoleExecutionReceipt | undefined>;
}

// The launch options behind the row: loaded for the selected scope, reread while a
// launch holds the backend lock, and refreshed on demand. Owns the options stores;
// the execution writers arrive as stable callbacks, so the load runs once per
// selection, never per render.
export function useRoleChatOptionsLoader(args: RoleChatOptionsLoaderArgs): OptionsFlowState & {
  isCurrentOptionsScope: (scope: RoleOptionsScope) => boolean;
  requestCatalogRefresh: () => void;
  requestExplicitOptionsRefresh: () => void;
} {
  const stores = useOptionsStores();
  const hasBoundSelection = Boolean(args.boundSelection);
  const settingsRevision = args.settingsRevision ?? 0;
  const lastSettingsRevisionRef = useRef(settingsRevision);
  const loadGenerationRef = useRef(0);
  const preserveReceiptRef = useRef(false);
  const {
    optionsState,
    savedCatalogState,
    optionsLoadingScope,
    optionsErrorState,
    setOptionsState,
    setSavedCatalogState,
  } = stores;
  const isCurrentOptionsScope = useCallback(
    (scope: RoleOptionsScope) =>
      sameRoleOptionsScope(roleOptionsScope(args.currentSelectionRef.current), scope),
    [args.currentSelectionRef],
  );
  const requestCatalogRefresh = useCallback(() => {
    stores.requestCatalogRefresh(args.bumpCatalogRefresh);
  }, [stores, args.bumpCatalogRefresh]);
  const requestExplicitOptionsRefresh = useCallback(() => {
    stores.requestExplicitOptionsRefresh(args.bumpOptionsRefresh);
  }, [stores, args.bumpOptionsRefresh]);
  useEffect(() => {
    if (lastSettingsRevisionRef.current === settingsRevision) return;
    lastSettingsRevisionRef.current = settingsRevision;
    loadGenerationRef.current += 1;
    preserveReceiptRef.current = true;
    setOptionsState(null);
    setSavedCatalogState(null);
  }, [settingsRevision, setOptionsState, setSavedCatalogState]);
  useEffect(() => runOptionsLoad({
    active: args.active,
    hasBoundSelection,
    selectionComplete: args.selectionComplete,
    documentScope: args.documentScope,
    optionsScope: args.optionsScope,
    optionsRefresh: args.optionsRefresh,
    catalogRefresh: args.catalogRefresh,
    settingsRevision,
    loadGenerationRef,
    preserveReceiptRef,
    resultReadRef: args.resultReadRef,
    activeRequestsRef: args.activeRequestsRef,
    waitForLaunch: args.waitForLaunch,
    isCurrentOptionsScope,
    setOptionsLoadingScope: stores.setOptionsLoadingScope,
    setOptionsErrorState: stores.setOptionsErrorState,
    setOptionsState: stores.setOptionsState,
    setSavedCatalogState: stores.setSavedCatalogState,
    setExecutionState: args.setExecutionState,
    setExecutionErrorState: args.setExecutionErrorState,
    updateActiveRequest: args.updateActiveRequest,
    rememberExecution: args.rememberExecution,
    rememberFailureExecution: args.rememberFailureExecution,
    fetchExecutionResult: args.fetchExecutionResult,
    sentCatalogRefresh: stores.sentCatalogRefresh,
    explicitOptionsRefresh: stores.explicitOptionsRefresh,
  }), [args.active, hasBoundSelection, args.selectionComplete, args.documentScope, args.optionsScope, args.optionsRefresh, args.catalogRefresh, settingsRevision, args.resultReadRef, args.activeRequestsRef, args.waitForLaunch, isCurrentOptionsScope, stores.setOptionsLoadingScope, stores.setOptionsErrorState, stores.setOptionsState, stores.setSavedCatalogState, args.setExecutionState, args.setExecutionErrorState, args.updateActiveRequest, args.rememberExecution, args.rememberFailureExecution, args.fetchExecutionResult, stores.sentCatalogRefresh, stores.explicitOptionsRefresh]);
  return {
    optionsState,
    savedCatalogState,
    optionsLoadingScope,
    optionsErrorState,
    isCurrentOptionsScope,
    requestCatalogRefresh,
    requestExplicitOptionsRefresh,
  };
}
