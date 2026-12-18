import { useEffect, useRef } from 'react';
import type { FetchRoleExecutionResultOptions } from '../roleChatResult';
import {
  GUIDED_PIPELINE_EXECUTION_KIND,
  type RoleDocumentScope,
  type RoleExecutionReceipt,
  type RoleScopedExecution,
} from '../roleLaunchModel';

export const PIPELINE_POLL_INTERVAL_MS = 2500;
export const PIPELINE_POLL_MAX_ERRORS = 3;

function isPollingPipelineExecution(execution: RoleScopedExecution | undefined): boolean {
  if (execution?.executionKind !== GUIDED_PIPELINE_EXECUTION_KIND) return false;
  const status = execution.status.toLowerCase();
  return status === 'starting' || status === 'running';
}

function isExternallyWakeablePipelineExecution(
  execution: RoleScopedExecution | undefined,
): boolean {
  if (execution?.executionKind !== GUIDED_PIPELINE_EXECUTION_KIND) return false;
  const status = execution.status.toLowerCase();
  return status === 'held' || status === 'completed';
}

type FetchResultFn = (
  scope: RoleDocumentScope,
  reportNotFound: boolean,
  requestId?: string,
  options?: FetchRoleExecutionResultOptions,
) => Promise<RoleExecutionReceipt | undefined>;

function startPipelinePollLoop(args: {
  scopeRef: { current: RoleDocumentScope };
  fetchRef: { current: FetchResultFn };
  onConflictRef: { current: (() => void) | undefined };
  requestId: string | undefined;
}): () => void {
  let cancelled = false;
  let inFlight = false;
  let consecutiveErrors = 0;
  const controller = new AbortController();
  const stop = () => {
    if (cancelled) return;
    cancelled = true;
    controller.abort();
    window.clearInterval(timer);
  };
  const onFailure = () => {
    if (cancelled) return;
    consecutiveErrors += 1;
    if (consecutiveErrors >= PIPELINE_POLL_MAX_ERRORS) stop();
  };
  const pollOnce = () => {
    if (cancelled || inFlight) return;
    inFlight = true;
    let httpStatus: number | undefined;
    void args.fetchRef
      .current(args.scopeRef.current, false, args.requestId, {
        signal: controller.signal,
        onHttpStatus: (status) => {
          httpStatus = status;
        },
      })
      .then((receipt) => {
        if (cancelled) return;
        if (httpStatus === 404) {
          stop();
          return;
        }
        if (httpStatus === 409) {
          stop();
          args.onConflictRef.current?.();
          return;
        }
        if (!receipt) {
          onFailure();
          return;
        }
        consecutiveErrors = 0;
        if (!isPollingPipelineExecution(receipt)) stop();
      }, onFailure)
      .finally(() => {
        inFlight = false;
      });
  };
  const timer = window.setInterval(pollOnce, PIPELINE_POLL_INTERVAL_MS);
  return stop;
}

/**
 * Poll `/api/role-launch/result` every 2500ms while a guided-curation-pipeline seat is
 * starting or running. Keyed by `(requestId, scope, repairRound)` so stale replies are
 * aborted and ignored, page reloads resume polling automatically, repair restarts re-enter
 * polling, and 404/409/repeated failures terminate polling cleanly.
 */
export function usePipelineExecutionPolling(args: {
  active: boolean;
  documentScope: RoleDocumentScope;
  execution: RoleScopedExecution | undefined;
  fetchExecutionResult: FetchResultFn;
  onConflict?: () => void;
  /** Projection signal for the selected leaf so held->open and completed->repair refresh cleanly. */
  taskSignal?: string;
}): void {
  const { active, documentScope, execution, fetchExecutionResult, onConflict, taskSignal } = args;
  const polling = active && isPollingPipelineExecution(execution);
  const wakeable = active && isExternallyWakeablePipelineExecution(execution);
  const requestId = execution?.requestId;
  const repairRound = execution?.repairRound ?? 1;
  const scopeKey = JSON.stringify(documentScope);
  const scopeRef = useRef(documentScope);
  scopeRef.current = documentScope;
  const fetchRef = useRef(fetchExecutionResult);
  fetchRef.current = fetchExecutionResult;
  const onConflictRef = useRef(onConflict);
  onConflictRef.current = onConflict;
  const seenSignalRef = useRef<string | undefined>(undefined);

  useEffect(() => {
    if (!polling) return;
    return startPipelinePollLoop({ scopeRef, fetchRef, onConflictRef, requestId });
  }, [polling, requestId, repairRound, scopeKey]);

  useEffect(() => {
    if (!wakeable || taskSignal === undefined) {
      seenSignalRef.current = taskSignal;
      return;
    }
    const prior = seenSignalRef.current;
    seenSignalRef.current = taskSignal;
    if (prior === undefined || prior === taskSignal) return;
    void fetchRef.current(scopeRef.current, false, requestId);
  }, [wakeable, taskSignal, requestId, scopeKey]);

  useEffect(() => {
    if (!wakeable) return;
    const refreshOnFocus = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
      void fetchRef.current(scopeRef.current, false, requestId);
    };
    window.addEventListener('focus', refreshOnFocus);
    document.addEventListener('visibilitychange', refreshOnFocus);
    return () => {
      window.removeEventListener('focus', refreshOnFocus);
      document.removeEventListener('visibilitychange', refreshOnFocus);
    };
  }, [wakeable, requestId, scopeKey]);
}
