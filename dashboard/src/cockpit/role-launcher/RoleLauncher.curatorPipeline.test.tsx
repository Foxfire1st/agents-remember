import { cleanup, render, screen, act } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  CURATOR_PIPELINE_AGENT_ID,
  GUIDED_PIPELINE_EXECUTION_KIND,
  launchChoiceProblem,
  matchesModelChoice,
  type RoleAgentChoice,
  type RoleDefaults,
  type RoleDocumentScope,
  type RoleExecutionReceipt,
  type RoleLaunchSelection,
  type RoleScopedExecution,
} from '../roleLaunchModel';
import { resolveAgentChoice } from './roleLauncherDisplay';
import { resolveLaunchReadiness, startButtonTitle } from './roleLauncherReadiness';
import { RoleLauncher } from './RoleLauncher';
import { RoleExecutionStatus } from '../RoleExecutionStatus';
import { chatFrameTarget } from '../roleChatTarget';
import {
  PIPELINE_POLL_INTERVAL_MS,
  PIPELINE_POLL_MAX_ERRORS,
  usePipelineExecutionPolling,
} from './usePipelineExecutionPolling';
import { useShownModelOptions } from '../roleChatModelOptions';
import {
  fetchRoleExecutionResult,
  type FetchRoleExecutionResultOptions,
  type ResultFlowState,
} from '../roleChatResult';
import { useRoleChatControls } from '../roleChatControls';
import { ModeOverrideSelect } from './ModeOverrideSelect';

const PIPELINE_AGENT: RoleAgentChoice = {
  id: CURATOR_PIPELINE_AGENT_ID,
  label: 'Guided pipeline',
  modes: [],
  models: [
    {
      id: 'LocalQwen',
      label: 'Local Qwen',
      isDefault: true,
      efforts: [],
      features: [],
      available: true,
    },
    {
      id: 'CloudClaude',
      label: 'Cloud Claude',
      efforts: [],
      features: [],
      available: true,
    },
    {
      id: 'CloudCodex',
      label: 'Cloud Codex',
      efforts: [],
      features: [],
      available: false,
      unavailableReason: 'Non-Claude host_seat harness codex is excluded on Paseo 0.17.4.',
    },
  ],
};

const CLAUDE_AGENT: RoleAgentChoice = {
  id: 'claude',
  label: 'Claude',
  modes: [{ id: 'plan', label: 'Plan' }],
  models: [{ id: 'claude-sonnet-4-6', label: 'Sonnet', isDefault: true }],
};

const LEAF_SELECTION: RoleLaunchSelection = {
  role: 'curator',
  masterDocumentRef: { repository: 'demo', path: '261210_demo/task.json' },
  taskDocumentRef: { repository: 'demo', path: '261210_demo/01_leaf.json' },
};

const LEAF_SCOPE: RoleDocumentScope = {
  role: 'curator',
  masterDocumentRef: { repository: 'demo', path: '261210_demo/task.json' },
  taskDocumentRef: { repository: 'demo', path: '261210_demo/01_leaf.json' },
};

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('curator-pipeline selector model and readiness', () => {
  it('enforces exact case-sensitive profile matching without fuzzy label fallback', () => {
    const profile = PIPELINE_AGENT.models[0];
    expect(matchesModelChoice(CURATOR_PIPELINE_AGENT_ID, profile, 'LocalQwen')).toBe(true);
    expect(matchesModelChoice(CURATOR_PIPELINE_AGENT_ID, profile, 'localqwen')).toBe(false);
    expect(matchesModelChoice(CURATOR_PIPELINE_AGENT_ID, profile, 'Local Qwen')).toBe(false);

    const defaults: RoleDefaults = {
      agent: CURATOR_PIPELINE_AGENT_ID,
      model: 'localqwen',
    };
    const choice = resolveAgentChoice([PIPELINE_AGENT, CLAUDE_AGENT], defaults, LEAF_SELECTION);
    expect(choice.defaultModel).toBeUndefined();
    expect(
      launchChoiceProblem(defaults, [PIPELINE_AGENT], {
        agentId: CURATOR_PIPELINE_AGENT_ID,
        modelId: 'Local Qwen',
      }),
    ).toContain('is not offered');
  });

  it('disables Start and shows unavailableReason for excluded non-Claude host_seat profile', () => {
    const defaults: RoleDefaults = {
      agent: CURATOR_PIPELINE_AGENT_ID,
      model: 'LocalQwen',
      settingsPath: '/home/user/.agents-remember/settings.json',
      choices: {
        agent: { value: CURATOR_PIPELINE_AGENT_ID, source: 'our settings' },
        model: { value: 'LocalQwen', source: 'our settings' },
      },
    };
    const selection: RoleLaunchSelection = {
      ...LEAF_SELECTION,
      agentOverride: { agentId: CURATOR_PIPELINE_AGENT_ID, modelId: 'CloudCodex' },
    };
    const readiness = resolveLaunchReadiness({
      selection,
      roleDefaults: defaults,
      agents: [PIPELINE_AGENT, CLAUDE_AGENT],
      currentScopedExecution: undefined,
      optionsReady: true,
      busy: false,
      retryRequestId: undefined,
    });
    expect(readiness.canStart).toBe(false);
    expect(readiness.choiceProblem).toContain('0.17.4');

    render(
      <RoleLauncher
        tasks={[]}
        roleDefaults={defaults}
        agents={[PIPELINE_AGENT, CLAUDE_AGENT]}
        selection={selection}
        optionsReady={true}
        optionsLoading={false}
        busy={false}
        optionsError={null}
        executionError={null}
        onSelectionChange={vi.fn()}
        onLaunch={vi.fn(async () => {})}
        onRevive={vi.fn(async () => {})}
        onRetry={vi.fn(async () => {})}
        onRefreshOptions={vi.fn()}
        onRefreshCatalog={vi.fn()}
        onRefreshResult={vi.fn()}
      />,
    );
    expect(screen.queryByLabelText('Role mode override')).toBeNull();
    expect(screen.queryByLabelText('Role effort override')).toBeNull();
    expect((screen.getByRole('button', { name: 'Start role' }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByRole('alert').textContent).toContain('0.17.4');
    expect(screen.getByLabelText('Role agent override').getAttribute('title')).toContain(
      '/home/user/.agents-remember/settings.json',
    );
  });

  it('keeps Start disabled with clear title on held and occupied terminal pipeline seats', () => {
    const defaults: RoleDefaults = {
      agent: CURATOR_PIPELINE_AGENT_ID,
      model: 'LocalQwen',
    };
    const heldExec: RoleScopedExecution = {
      status: 'held',
      canStart: false,
      canRevive: false,
      executionKind: GUIDED_PIPELINE_EXECUTION_KIND,
      pipelineProfile: 'LocalQwen',
    };
    const heldReadiness = resolveLaunchReadiness({
      selection: LEAF_SELECTION,
      roleDefaults: defaults,
      agents: [PIPELINE_AGENT],
      currentScopedExecution: heldExec,
      optionsReady: true,
      busy: false,
      retryRequestId: undefined,
    });
    expect(heldReadiness.canStart).toBe(false);
    expect(startButtonTitle(heldReadiness, heldExec, defaults)).toContain('Reviewer code PASS');

    const completedExec: RoleScopedExecution = {
      status: 'completed',
      canStart: false,
      canRevive: false,
      executionKind: GUIDED_PIPELINE_EXECUTION_KIND,
      pipelineProfile: 'LocalQwen',
    };
    const completedReadiness = resolveLaunchReadiness({
      selection: LEAF_SELECTION,
      roleDefaults: defaults,
      agents: [PIPELINE_AGENT],
      currentScopedExecution: completedExec,
      optionsReady: true,
      busy: false,
      retryRequestId: undefined,
    });
    expect(completedReadiness.canStart).toBe(false);
    expect(startButtonTitle(completedReadiness, completedExec, defaults)).toContain(
      'until retired or replaced',
    );
  });
});

describe('curator-pipeline execution status, frame target, and live polling', () => {
  it('renders compact running status and single role=alert on failed pipeline execution', () => {
    const { rerender } = render(
      <RoleExecutionStatus
        className="meta"
        execution={{
          status: 'running',
          canStart: false,
          canRevive: false,
          executionKind: GUIDED_PIPELINE_EXECUTION_KIND,
          pipelineProfile: 'LocalQwen',
        }}
      />,
    );
    expect(screen.getByTestId('role-pipeline-status').textContent).toContain('LocalQwen');

    rerender(
      <RoleExecutionStatus
        className="meta"
        execution={{
          status: 'failed',
          canStart: false,
          canRevive: false,
          executionKind: GUIDED_PIPELINE_EXECUTION_KIND,
          stopReason: 'lease_busy',
          detail: 'Another curation run holds the writer lease.',
        }}
      />,
    );
    expect(screen.getByRole('alert').textContent).toContain('writer lease');
  });

  it('returns paseo-agent target for attached observer seats and null for held or headless pipeline seats', () => {
    expect(
      chatFrameTarget(null, {
        status: 'running',
        executionKind: GUIDED_PIPELINE_EXECUTION_KIND,
        hostAgentExists: false,
        execution: { kind: GUIDED_PIPELINE_EXECUTION_KIND, agentId: 'cur-1' },
      }),
    ).toBeNull();
    expect(
      chatFrameTarget(null, {
        status: 'held',
        executionKind: GUIDED_PIPELINE_EXECUTION_KIND,
        hostAgentExists: false,
        execution: {},
      }),
    ).toBeNull();
    expect(
      chatFrameTarget(null, {
        status: 'running',
        executionKind: GUIDED_PIPELINE_EXECUTION_KIND,
        hostAgentExists: true,
        execution: { kind: 'paseo-agent', agentId: 'cur-obs-1', workspaceId: 'ws-leaf' },
      }),
    ).toEqual({ agentId: 'cur-obs-1', workspaceId: 'ws-leaf' });
  });

  it('polls every 2500ms while running, stops on terminal, and re-enters on repair restart', async () => {
    vi.useFakeTimers();
    const runningExec: RoleScopedExecution = {
      status: 'running',
      requestId: 'req-1',
      repairRound: 1,
      canStart: false,
      canRevive: false,
      executionKind: GUIDED_PIPELINE_EXECUTION_KIND,
    };
    const fetchExecutionResult = vi.fn(
      async (
        _scope: RoleDocumentScope,
        _report: boolean,
        _reqId?: string,
        _opts?: FetchRoleExecutionResultOptions,
      ): Promise<RoleExecutionReceipt | undefined> => ({
        status: 'running',
        requestId: 'req-1',
        canStart: false,
        canRevive: false,
        executionKind: GUIDED_PIPELINE_EXECUTION_KIND,
      }),
    );

    function Harness({
      active,
      execution,
      scope,
    }: {
      active: boolean;
      execution: RoleScopedExecution | undefined;
      scope: RoleDocumentScope;
    }) {
      usePipelineExecutionPolling({
        active,
        documentScope: scope,
        execution,
        fetchExecutionResult,
      });
      return null;
    }

    const { rerender } = render(
      <Harness active={true} execution={runningExec} scope={LEAF_SCOPE} />,
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(PIPELINE_POLL_INTERVAL_MS);
      await vi.advanceTimersByTimeAsync(PIPELINE_POLL_INTERVAL_MS);
    });
    expect(fetchExecutionResult).toHaveBeenCalledTimes(2);
    expect(fetchExecutionResult.mock.calls[1]?.[0]).toEqual(LEAF_SCOPE);
    expect(fetchExecutionResult.mock.calls[1]?.[1]).toBe(false);
    expect(fetchExecutionResult.mock.calls[1]?.[2]).toBe('req-1');
    expect(fetchExecutionResult.mock.calls[1]?.[3]?.signal).toBeInstanceOf(AbortSignal);

    // Stops polling once terminal.
    rerender(
      <Harness
        active={true}
        execution={{ ...runningExec, status: 'completed' }}
        scope={LEAF_SCOPE}
      />,
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(PIPELINE_POLL_INTERVAL_MS * 3);
    });
    expect(fetchExecutionResult).toHaveBeenCalledTimes(2);

    // Re-enters polling when a repair round restarts on the same seat.
    rerender(
      <Harness
        active={true}
        execution={{ ...runningExec, status: 'running', repairRound: 2 }}
        scope={LEAF_SCOPE}
      />,
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(PIPELINE_POLL_INTERVAL_MS);
    });
    expect(fetchExecutionResult).toHaveBeenCalledTimes(3);
  });

  it('refreshes held and completed pipeline seats on taskSignal change or window focus without continuous polling', async () => {
    const fetchExecutionResult = vi.fn(
      async (): Promise<RoleExecutionReceipt | undefined> => ({
        status: 'held',
        requestId: 'req-held',
        canStart: false,
        canRevive: false,
        executionKind: GUIDED_PIPELINE_EXECUTION_KIND,
      }),
    );

    function SignalHarness({
      status,
      taskSignal,
    }: {
      status: string;
      taskSignal: string;
    }) {
      usePipelineExecutionPolling({
        active: true,
        documentScope: LEAF_SCOPE,
        execution: {
          status,
          requestId: 'req-held',
          canStart: false,
          canRevive: false,
          executionKind: GUIDED_PIPELINE_EXECUTION_KIND,
        },
        fetchExecutionResult,
        taskSignal,
      });
      return null;
    }

    const { rerender } = render(<SignalHarness status="held" taskSignal="started|t1" />);
    expect(fetchExecutionResult).toHaveBeenCalledTimes(0);

    // External Reviewer code PASS changes the leaf task signal -> one targeted refresh.
    rerender(<SignalHarness status="held" taskSignal="started|t2" />);
    expect(fetchExecutionResult).toHaveBeenCalledTimes(1);

    // Completed seat refreshes once on focus (e.g. after external Reviewer BLOCK).
    rerender(<SignalHarness status="completed" taskSignal="started|t2" />);
    act(() => {
      window.dispatchEvent(new Event('focus'));
    });
    expect(fetchExecutionResult).toHaveBeenCalledTimes(2);
  });

  it('aborts in-flight poll on unmount, stops on 404/409/error cap, and discards stale requestId', async () => {
    vi.useFakeTimers();
    const signals: AbortSignal[] = [];
    const onConflict = vi.fn();
    let nextStatus: number | undefined;
    const fetchExecutionResult = vi.fn(
      async (
        _scope: RoleDocumentScope,
        _report: boolean,
        _reqId?: string,
        opts?: FetchRoleExecutionResultOptions,
      ): Promise<RoleExecutionReceipt | undefined> => {
        if (opts?.signal) signals.push(opts.signal);
        if (nextStatus !== undefined) opts?.onHttpStatus?.(nextStatus);
        return undefined;
      },
    );

    function Harness({
      execution,
    }: {
      execution: RoleScopedExecution;
    }) {
      usePipelineExecutionPolling({
        active: true,
        documentScope: LEAF_SCOPE,
        execution,
        fetchExecutionResult,
        onConflict,
      });
      return null;
    }

    const baseExec: RoleScopedExecution = {
      status: 'running',
      requestId: 'req-abort',
      repairRound: 1,
      canStart: false,
      canRevive: false,
      executionKind: GUIDED_PIPELINE_EXECUTION_KIND,
    };

    // Unmount aborts in-flight AbortSignal.
    const { unmount } = render(<Harness execution={baseExec} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(PIPELINE_POLL_INTERVAL_MS);
    });
    expect(signals[0]?.aborted).toBe(false);
    unmount();
    expect(signals[0]?.aborted).toBe(true);

    // 404 stops polling immediately.
    fetchExecutionResult.mockClear();
    nextStatus = 404;
    const h404 = render(<Harness execution={{ ...baseExec, requestId: 'req-404' }} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(PIPELINE_POLL_INTERVAL_MS * 4);
    });
    expect(fetchExecutionResult).toHaveBeenCalledTimes(1);
    h404.unmount();

    // 409 stops polling and invokes onConflict.
    fetchExecutionResult.mockClear();
    onConflict.mockClear();
    nextStatus = 409;
    const h409 = render(<Harness execution={{ ...baseExec, requestId: 'req-409' }} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(PIPELINE_POLL_INTERVAL_MS * 4);
    });
    expect(fetchExecutionResult).toHaveBeenCalledTimes(1);
    expect(onConflict).toHaveBeenCalledTimes(1);
    h409.unmount();

    // Repeated undefined/error polls stop after PIPELINE_POLL_MAX_ERRORS.
    fetchExecutionResult.mockClear();
    nextStatus = 500;
    const h500 = render(<Harness execution={{ ...baseExec, requestId: 'req-500' }} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(PIPELINE_POLL_INTERVAL_MS * (PIPELINE_POLL_MAX_ERRORS + 3));
    });
    expect(fetchExecutionResult).toHaveBeenCalledTimes(PIPELINE_POLL_MAX_ERRORS);
    h500.unmount();

    // fetchRoleExecutionResult silently ignores AbortError and bails after fetch/json abort.
    const setExecutionErrorState = vi.fn();
    const rememberExecution = vi.fn();
    const onHttpStatus = vi.fn();
    const state: ResultFlowState = {
      activeRequestsRef: { current: {} },
      isCurrentExecutionTarget: () => true,
      updateActiveRequest: vi.fn(),
      rememberExecution,
      waitForLaunch: vi.fn(),
      setExecutionErrorState,
    };
    const abortCtrl1 = new AbortController();
    abortCtrl1.abort();
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockRejectedValueOnce(new DOMException('aborted', 'AbortError'));
    await fetchRoleExecutionResult(state, LEAF_SCOPE, false, 'req-current', {
      signal: abortCtrl1.signal,
      onHttpStatus,
    });
    expect(setExecutionErrorState).not.toHaveBeenCalled();

    // Abort right after fetch resolves (before continuation runs): zero status/state writes.
    const abortCtrl2 = new AbortController();
    fetchSpy.mockImplementationOnce(async () => {
      const resp = new Response(JSON.stringify({ status: 'completed', requestId: 'req-current' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
      abortCtrl2.abort();
      return resp;
    });
    await fetchRoleExecutionResult(state, LEAF_SCOPE, false, 'req-current', {
      signal: abortCtrl2.signal,
      onHttpStatus,
    });
    expect(onHttpStatus).not.toHaveBeenCalled();
    expect(rememberExecution).not.toHaveBeenCalled();
    expect(setExecutionErrorState).not.toHaveBeenCalled();

    // Abort while response.json() is settling: zero execution/error state writes.
    const abortCtrl3 = new AbortController();
    fetchSpy.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: async () => {
        abortCtrl3.abort();
        return { status: 'completed', requestId: 'req-current' };
      },
    } as Response);
    await fetchRoleExecutionResult(state, LEAF_SCOPE, false, 'req-current', {
      signal: abortCtrl3.signal,
      onHttpStatus,
    });
    expect(onHttpStatus).toHaveBeenCalledTimes(1);
    expect(rememberExecution).not.toHaveBeenCalled();
    expect(setExecutionErrorState).not.toHaveBeenCalled();

    // Real useRoleChatControls (usesRequestReceipts === false) rejects stale req-1 after req-2.
    let controls: ReturnType<typeof useRoleChatControls> | undefined;
    const selectionRef = { current: LEAF_SELECTION };
    function ControlsProbe() {
      controls = useRoleChatControls({
        waitForLaunch: vi.fn(),
        requestOptionsRefresh: vi.fn(),
        currentSelectionRef: selectionRef,
        onExecution: undefined,
        setReport: vi.fn(),
      });
      return null;
    }
    const probe = render(<ControlsProbe />);
    act(() => {
      controls!.rememberExecution(LEAF_SCOPE, {
        status: 'running',
        requestId: 'req-2',
        canStart: false,
        canRevive: false,
        executionKind: GUIDED_PIPELINE_EXECUTION_KIND,
      });
    });
    expect(controls!.isCurrentExecutionTarget(LEAF_SCOPE, 'req-1')).toBe(false);
    expect(controls!.isCurrentExecutionTarget(LEAF_SCOPE, 'req-2')).toBe(true);

    fetchSpy.mockResolvedValueOnce(
      new Response(JSON.stringify({ status: 'completed', requestId: 'req-1' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    await act(async () => {
      await controls!.fetchExecutionResult(LEAF_SCOPE, false, 'req-1');
    });
    expect(controls!.executionState?.value.requestId).toBe('req-2');
    expect(controls!.executionState?.value.status).toBe('running');

    fetchSpy.mockResolvedValueOnce(
      new Response(JSON.stringify({ status: 'completed', requestId: 'req-2' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    await act(async () => {
      await controls!.fetchExecutionResult(LEAF_SCOPE, false, 'req-2');
    });
    expect(controls!.executionState?.value.requestId).toBe('req-2');
    expect(controls!.executionState?.value.status).toBe('completed');
    probe.unmount();
    fetchSpy.mockRestore();
  });

  it('accepts Mode-2 pipeline modelOptions payload as fresh in useShownModelOptions', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          modelOptions: {
            agentId: CURATOR_PIPELINE_AGENT_ID,
            modelId: 'LocalQwen',
            efforts: [],
            defaultEffort: null,
            serviceTiers: [],
            serviceTierError: null,
            features: [],
            discovery: {
              features: { source: 'fresh', readAt: null },
              serviceTiers: { source: 'fresh', readAt: null },
            },
          },
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    );
    let latest: ReturnType<typeof useShownModelOptions> | undefined;
    function Probe() {
      latest = useShownModelOptions({
        catalog: {
          agents: [PIPELINE_AGENT],
          roleDefaults: { agent: CURATOR_PIPELINE_AGENT_ID, model: 'LocalQwen', available: true },
        },
        selection: LEAF_SELECTION,
        scope: LEAF_SCOPE,
        metadataGeneration: 0,
        active: true,
        catalogRefresh: 0,
        optionsRefresh: 0,
        waitForLaunch: vi.fn(),
      });
      return null;
    }
    render(<Probe />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(latest?.fresh).toBe(true);
    expect(latest?.pending).toBe(false);
    fetchSpy.mockRestore();
  });

  it('surfaces catalogDiscovery.warning and hides ModeOverrideSelect during pipeline load', () => {
    render(
      <RoleExecutionStatus
        className="meta"
        catalogWarning="Paseo is unreachable; only local guided pipeline profiles are available."
      />,
    );
    expect(screen.getByTestId('role-catalog-warning').textContent).toContain('Paseo is unreachable');

    const { container } = render(
      <ModeOverrideSelect
        selection={LEAF_SELECTION}
        roleDefaults={{ agent: CURATOR_PIPELINE_AGENT_ID, model: 'LocalQwen' }}
        choice={{
          selectedAgent: undefined,
          selectedAgentId: CURATOR_PIPELINE_AGENT_ID,
          selectedAgentLabel: 'Guided pipeline',
          selectedModel: undefined,
          selectedModelId: 'LocalQwen',
          defaultModel: undefined,
          defaultEffort: undefined,
          usesRoleEffort: false,
          models: [],
          efforts: [],
        }}
        launchSelection={LEAF_SELECTION}
        selectedAgentId={CURATOR_PIPELINE_AGENT_ID}
        optionsReady={false}
        optionsLoading={true}
        busy={false}
        retryLocked={false}
        onSelectionChange={vi.fn()}
      />,
    );
    expect(container.firstChild).toBeNull();
  });
});
