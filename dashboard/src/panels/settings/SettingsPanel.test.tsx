import { StrictMode } from 'react';

import { act, cleanup, fireEvent, render, waitFor, within } from '@testing-library/react';
import axe from 'axe-core';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { RoleAgentChoice } from '../../data/paseoCatalog';
import type { SettingsStateResponse, SettingsValidateResponse } from '../../data/settingsApi';
import { dashboardStore } from '../../data/store';
import { SettingsPanel } from './SettingsPanel';

const SAMPLE_AGENTS: RoleAgentChoice[] = [
  {
    id: 'claude',
    label: 'Claude',
    modelsKnown: true,
    modesKnown: true,
    modes: [
      { id: 'default', label: 'Default' },
      { id: 'auto', label: 'Auto' },
    ],
    defaultModeId: 'default',
    models: [
      {
        id: 'claude-opus',
        label: 'Claude Opus',
        isDefault: true,
        efforts: [
          { id: 'high', label: 'High' },
          { id: 'max', label: 'Max' },
        ],
        defaultEffort: 'high',
        serviceTiers: [{ id: 'priority', label: 'Priority' }],
        features: [
          {
            id: 'service_tier',
            label: 'Speed',
            type: 'select',
            value: 'standard',
            options: [{ id: 'priority', label: 'Priority' }],
            permissionBearing: false,
          },
          {
            id: 'plan_mode',
            label: 'Plan mode',
            type: 'toggle',
            value: false,
            permissionBearing: true,
          },
        ],
        discovery: {
          efforts: { source: 'fresh', readAt: '2026-12-31T15:00:00Z' },
          features: { source: 'fresh', readAt: '2026-12-31T15:00:00Z' },
          serviceTiers: { source: 'fresh', readAt: '2026-12-31T15:00:00Z' },
        },
      },
    ],
  },
  {
    id: 'codex',
    label: 'Codex',
    modelsKnown: true,
    modesKnown: true,
    modes: [{ id: 'auto', label: 'Auto' }],
    defaultModeId: 'auto',
    models: [
      {
        id: 'gpt-5',
        label: 'GPT-5',
        isDefault: true,
        efforts: [
          { id: 'medium', label: 'Medium' },
          { id: 'high', label: 'High' },
        ],
        defaultEffort: 'medium',
        serviceTiers: [
          { id: 'fast', label: 'Fast' },
          { id: 'flex', label: 'Flex' },
        ],
        features: [
          {
            id: 'service_tier',
            label: 'Speed',
            type: 'select',
            value: 'flex',
            options: [
              { id: 'fast', label: 'Fast' },
              { id: 'flex', label: 'Flex' },
            ],
            permissionBearing: false,
          },
          {
            id: 'auto_accept',
            label: 'Auto accept',
            type: 'toggle',
            value: false,
            permissionBearing: true,
          },
        ],
        discovery: {
          efforts: { source: 'fresh', readAt: '2026-12-31T15:00:00Z' },
          features: { source: 'fresh', readAt: '2026-12-31T15:00:00Z' },
          serviceTiers: { source: 'fresh', readAt: '2026-12-31T15:00:00Z' },
        },
      },
    ],
  },
  {
    id: 'curator-pipeline',
    label: 'Guided pipeline',
    curatorOnly: true,
    modelsKnown: true,
    modesKnown: true,
    modes: [],
    models: [
      { id: 'LocalQwen', label: 'Local Qwen', isDefault: true, available: true },
      {
        id: 'CloudCodex',
        label: 'Cloud Codex',
        available: false,
        unavailableReason: 'Non-Claude host_seat harness excluded.',
      },
    ],
  },
];

function sampleState(overrides: Partial<SettingsStateResponse> = {}): SettingsStateResponse {
  return {
    ok: true,
    userPath: '/home/user/.config/agents-remember/settings.json',
    fileExists: true,
    etag: 'etag-1',
    hostOnline: true,
    hostStatusDetail: null,
    protection: {
      userPath: '/home/user/.config/agents-remember/settings.json',
      fileExists: true,
      fileOpen: false,
      folderOpen: false,
      closeCommand: 'agents-remember settings-close',
      editCommand: 'agents-remember settings-edit',
    },
    settings: {
      roles: {
        worker: {
          harness: 'claude',
          model: 'claude-opus',
          effort: 'high',
          mode: 'default',
          notes: 'Keep changes focused.',
        },
      },
      rolesPerLevel: {},
      spawn: { harness: 'codex' },
      harnesses: {},
      curatorPipeline: {},
      loops: { defaults: {} },
      roleMessageLimit: null,
      landing: {},
      qualityGate: {},
    },
    preservedExtraArgs: { roles: {}, rolesPerLevel: {}, harnesses: {} },
    preservedTopLevelKeys: ['$comment'],
    unusedKeys: [],
    loadError: null,
    repoId: null,
    availableRepos: ['demo-repo'],
    provenance: {
      repoOverrides: { source: null, fields: {} },
      hostProfiles: {
        readAt: '2026-12-31T15:00:00Z',
        roles: {
          worker: {
            profileId: 'prof-worker',
            profileName: 'worker',
            fields: { harness: 'codex', model: 'gpt-5' },
          },
        },
      },
    },
    writeToken: 'secret-runtime-token-123',
    ...overrides,
  };
}

interface MockSettingsBackendOptions {
  state?: () => SettingsStateResponse;
  validate?: (body: Record<string, unknown>) => Response | SettingsValidateResponse;
  save?: (body: Record<string, unknown>, headers: HeadersInit | undefined) => Response;
}

function stubSettingsBackend(options: MockSettingsBackendOptions = {}) {
  const calls: Array<{ url: string; method: string; body?: unknown; headers?: HeadersInit }> = [];
  const stateFactory = options.state ?? (() => sampleState());
  const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
    calls.push({ url, method, body, headers: init?.headers });

    if (url.startsWith('/api/settings/state')) {
      const parsedUrl = new URL(url, 'http://dashboard.test');
      const repo = parsedUrl.searchParams.get('repo');
      const current = stateFactory();
      if (repo === 'demo-repo') {
        return Response.json({
          ...current,
          repoId: 'demo-repo',
          provenance: {
            ...current.provenance,
            repoOverrides: {
              source: '/projects/demo-repo/system/settings.json',
              fields: { 'orchestration.roles.worker.effort': 'max' },
            },
          },
        });
      }
      return Response.json(current);
    }

    if (url === '/api/settings/catalog') {
      const current = stateFactory();
      return Response.json({
        ok: true,
        hostOnline: current.hostOnline,
        agents: SAMPLE_AGENTS,
        curatorPipelineAgent: SAMPLE_AGENTS[2],
        roleProfiles: [],
        roleProfilesReadAt: '2026-12-31T15:00:00Z',
        catalogOrigin: current.hostOnline ? 'paseo:live' : 'paseo:saved',
        catalogDiscovery: {
          source: current.hostOnline ? 'fresh' : 'saved',
          readAt: '2026-12-31T15:00:00Z',
        },
        modelOptions: null,
        error: null,
      });
    }

    if (url === '/api/settings/user/validate') {
      if (options.validate) {
        const res = options.validate(body ?? {});
        return res instanceof Response ? res : Response.json(res);
      }
      return Response.json({
        ok: true,
        valid: true,
        hostOnline: true,
        fieldErrors: [],
        catalogErrors: [],
        catalogWarnings: [],
        dependentClears: [],
        deferredExtraArgsConflicts: [],
        diffText:
          '--- settings.json (current)\n+++ settings.json (candidate)\n@@ -1,2 +1,2 @@\n-  "effort": "high"\n+  "effort": "max"',
        changedPaths: ['orchestration.roles.worker.effort'],
      });
    }

    if (url === '/api/settings/user') {
      if (options.save) return options.save(body ?? {}, init?.headers);
      const next = stateFactory();
      next.etag = 'etag-2';
      next.settings.roles.worker = { ...next.settings.roles.worker, effort: 'max' };
      return Response.json({
        ok: true,
        saved: true,
        etag: 'etag-2',
        state: next,
        durabilityWarning: null,
        protectionRestoreError: null,
      });
    }

    return Response.json({ ok: false }, { status: 404 });
  });
  vi.stubGlobal('fetch', fetchMock);
  return { calls, fetchMock };
}

const originalMedia = window.matchMedia;

beforeEach(() => {
  vi.stubGlobal('CSS', { escape: (value: string) => value });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.matchMedia = originalMedia;
  window.localStorage.clear();
  window.sessionStorage.clear();
  dashboardStore.getState().reset();
});

describe('SettingsPanel core behavior and safety chrome', () => {
  it('lazy-loads only on first active=true with zero fetches while hidden', async () => {
    const backend = stubSettingsBackend();
    const view = render(<SettingsPanel active={false} />);
    expect(backend.calls).toHaveLength(0);

    view.rerender(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-fleet-table')).toBeTruthy());
    expect(backend.calls.some((c) => c.url === '/api/settings/state')).toBe(true);
    expect(backend.calls.some((c) => c.url === '/api/settings/catalog')).toBe(true);

    // Renders all 11 roles in the fleet table.
    const rows = within(view.getByTestId('settings-fleet-table')).getAllByRole('row');
    expect(rows).toHaveLength(12); // 1 header + 11 role rows
  });

  it('edits role + permission-bearing feature, previews inline diff, saves with X-AR-Settings-Token, and bumps settingsRevision', async () => {
    const backend = stubSettingsBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('fleet-role-row-worker')).toBeTruthy());
    expect(view.queryByTestId('settings-role-editor')).toBeNull();
    fireEvent.click(view.getByTestId('fleet-role-row-worker'));
    await waitFor(() => expect(view.getByLabelText('Worker effort')).toBeTruthy());

    // Permission-bearing feature is editable in Settings with an amber-caution tri-state control + permission badge.
    expect(view.getByTestId('feature-permission-badge-plan_mode').textContent).toBe('permission');
    const planGroup = view.getByRole('radiogroup', { name: 'Plan mode' });
    const planOn = within(planGroup).getByRole('radio', { name: 'On' });
    fireEvent.click(planOn);
    expect(planOn.getAttribute('aria-checked')).toBe('true');
    expect(planOn.getAttribute('data-caution')).toBe('true');

    fireEvent.change(view.getByLabelText('Worker effort'), { target: { value: 'max' } });
    expect(view.getByTestId('settings-dirty-count').textContent).toContain('2 unsaved');

    // Inline JSON diff preview via POST /api/settings/user/validate.
    fireEvent.click(view.getByRole('button', { name: 'Review JSON diff' }));
    await waitFor(() => expect(view.getByTestId('settings-diff-panel')).toBeTruthy());
    expect(view.getByTestId('settings-diff-panel').textContent).toContain('"effort": "max"');

    // Save sends typed path ops + X-AR-Settings-Token, never persists token to storage, bumps revision.
    expect(dashboardStore.getState().settingsRevision).toBe(0);
    fireEvent.click(view.getByRole('button', { name: 'Save all · 2' }));
    await waitFor(() => expect(view.getByTestId('settings-save-notice')).toBeTruthy());

    const saveCall = backend.calls.find((c) => c.url === '/api/settings/user');
    expect(saveCall).toBeTruthy();
    if (!saveCall) throw new Error('expected save call');
    expect((saveCall.headers as Record<string, string>)['X-AR-Settings-Token']).toBe(
      'secret-runtime-token-123',
    );
    expect(saveCall.body).toEqual({
      expectedEtag: 'etag-1',
      repoId: null,
      operations: [
        { op: 'set', path: ['orchestration', 'roles', 'worker', 'effort'], value: 'max' },
        {
          op: 'set',
          path: ['orchestration', 'roles', 'worker', 'featureValues', 'plan_mode'],
          value: true,
        },
      ],
    });
    expect(dashboardStore.getState().settingsRevision).toBe(1);
    expect(JSON.stringify(window.localStorage)).not.toContain('secret-runtime-token-123');
    expect(JSON.stringify(window.sessionStorage)).not.toContain('secret-runtime-token-123');
  });

  it('locks read-only when host is offline and preserves dirty drafts across offline/online recovery', async () => {
    let online = true;
    stubSettingsBackend({ state: () => sampleState({ hostOnline: online, hostStatusDetail: online ? null : 'daemon stopped' }) });
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('fleet-role-row-worker')).toBeTruthy());
    fireEvent.click(view.getByTestId('fleet-role-row-worker'));
    await waitFor(() => expect(view.getByLabelText('Worker effort')).toBeTruthy());

    fireEvent.change(view.getByLabelText('Worker effort'), { target: { value: 'max' } });
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(false);

    // Host drops offline on window focus -> draft preserved, editing & Save locked.
    online = false;
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    await waitFor(() => expect(view.getByTestId('settings-offline-banner')).toBeTruthy());
    expect(view.getByTestId('settings-offline-banner').textContent).toContain(
      'Host is offline — settings are locked until the host is back',
    );
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(true);
    expect((view.getByLabelText('Worker effort') as HTMLSelectElement).disabled).toBe(true);
    expect((view.getByLabelText('Worker effort') as HTMLSelectElement).value).toBe('max');

    // Host comes back -> clicking Refresh unlocks editing with dirty draft intact.
    online = true;
    fireEvent.click(within(view.getByTestId('settings-offline-banner')).getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(view.queryByTestId('settings-offline-banner')).toBeNull());
    expect((view.getByLabelText('Worker effort') as HTMLSelectElement).value).toBe('max');
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('renders 409 external conflict (preserving draft), protectionRestoreError, and corrupt loadError cleanly', async () => {
    const fresh = sampleState({ etag: 'etag-99' });
    fresh.settings.roles.worker = { harness: 'codex', model: 'gpt-5' };
    stubSettingsBackend({
      save: () =>
        Response.json(
          {
            ok: false,
            code: 'settings-modified-externally',
            detail: 'settings file changed on disk since last read',
            state: fresh,
          },
          { status: 409 },
        ),
    });

    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('fleet-role-row-worker')).toBeTruthy());
    fireEvent.click(view.getByTestId('fleet-role-row-worker'));
    await waitFor(() => expect(view.getByLabelText('Worker effort')).toBeTruthy());
    fireEvent.change(view.getByLabelText('Worker effort'), { target: { value: 'max' } });
    fireEvent.click(view.getByRole('button', { name: /^Save/ }));

    await waitFor(() => expect(view.getByTestId('settings-conflict-banner')).toBeTruthy());
    expect((view.getByLabelText('Worker effort') as HTMLSelectElement).value).toBe('max');
    fireEvent.click(view.getByRole('button', { name: 'Inspect fresh state' }));
    expect(view.getByTestId('settings-fresh-state-preview').textContent).toContain('gpt-5');
    view.unmount();

    // protectionRestoreError banner with copyable closeCommand.
    stubSettingsBackend({
      save: () =>
        Response.json({
          ok: true,
          saved: true,
          etag: 'etag-3',
          state: sampleState({ etag: 'etag-3' }),
          durabilityWarning: null,
          protectionRestoreError: {
            message: 'chmod failed on parent folder',
            currentMode: '0700',
            expectedMode: '0555',
            closeCommand: 'agents-remember settings-close --force',
          },
        }),
    });
    const restoreView = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(restoreView.getByTestId('fleet-role-row-worker')).toBeTruthy());
    fireEvent.click(restoreView.getByTestId('fleet-role-row-worker'));
    await waitFor(() => expect(restoreView.getByLabelText('Worker effort')).toBeTruthy());
    fireEvent.change(restoreView.getByLabelText('Worker effort'), { target: { value: 'max' } });
    fireEvent.click(restoreView.getByRole('button', { name: /^Save/ }));
    await waitFor(() => expect(restoreView.getByTestId('settings-restore-error')).toBeTruthy());
    expect(restoreView.getByTestId('settings-close-command').textContent).toBe(
      'agents-remember settings-close --force',
    );
    restoreView.unmount();

    // Corrupt file loadError disables Save and renders role="alert".
    stubSettingsBackend({
      state: () => sampleState({ loadError: 'Invalid JSON at line 4' }),
    });
    const corruptView = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(corruptView.getByTestId('settings-load-error')).toBeTruthy());
    expect(corruptView.getByTestId('settings-load-error').textContent).toContain('Invalid JSON');
    expect((corruptView.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('handles off-claude extraArgs prompt, role-specific stepUp/level rules, provenance repo selector, and empty <overwrite> live error', async () => {
    const backend = stubSettingsBackend({
      state: () =>
        sampleState({
          preservedExtraArgs: {
            roles: { worker: ['--beta-flag', '--custom-arg'] },
            rolesPerLevel: {},
            harnesses: {},
          },
        }),
    });

    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('fleet-role-row-worker')).toBeTruthy());
    fireEvent.click(view.getByTestId('fleet-role-row-worker'));
    await waitFor(() => expect(view.getByLabelText('Worker harness')).toBeTruthy());

    // Advanced stays collapsed by default; expanding shows preserved extraArgs chip, and switching off claude shows inline prompt.
    expect(view.queryByTestId('settings-preserved-extra-args')).toBeNull();
    fireEvent.click(view.getByTestId('settings-advanced-toggle'));
    expect(view.getByTestId('settings-preserved-extra-args').textContent).toContain('--beta-flag');
    fireEvent.change(view.getByLabelText('Worker harness'), { target: { value: 'codex' } });
    const prompt = view.getByTestId('extra-args-confirm-orchestration.roles.worker.extraArgs');
    expect(prompt.textContent).toContain('--beta-flag');
    fireEvent.click(within(prompt).getByRole('checkbox'));

    // Live empty <overwrite> error disables Save until instructions are supplied.
    fireEvent.change(view.getByLabelText('Worker instructions'), { target: { value: '<overwrite>' } });
    expect(view.getByTestId('settings-empty-overwrite-error')).toBeTruthy();
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(view.getByLabelText('Worker instructions'), {
      target: { value: '<overwrite>\nUse strict types.' },
    });
    expect(view.queryByTestId('settings-empty-overwrite-error')).toBeNull();

    // Provenance repo selector loads repo overrides without losing unsaved edits.
    fireEvent.change(view.getByLabelText('Provenance repository'), { target: { value: 'demo-repo' } });
    await waitFor(() =>
      expect(view.getByTestId('settings-provenance-panel').textContent).toContain(
        'orchestration.roles.worker.effort',
      ),
    );
    expect(view.getByTestId('settings-provenance-panel').textContent).toContain('prof-worker');
    expect((view.getByLabelText('Worker harness') as HTMLSelectElement).value).toBe('codex');

    // Save includes explicit extraArgs remove op.
    fireEvent.click(view.getByRole('button', { name: /^Save/ }));
    await waitFor(() => expect(view.getByTestId('settings-save-notice')).toBeTruthy());
    const saveCall = backend.calls.find((c) => c.url === '/api/settings/user');
    if (!saveCall) throw new Error('expected save call');
    expect((saveCall.body as { operations: unknown[] }).operations).toContainEqual({
      op: 'remove',
      path: ['orchestration', 'roles', 'worker', 'extraArgs'],
    });

    // Review Presenter hides Step-Up and level override; Consolidation Reviewer shows leaf note.
    fireEvent.click(view.getByTestId('settings-back-to-roles'));
    fireEvent.click(view.getByTestId('fleet-role-row-review-presenter'));
    expect(view.queryByTestId('settings-stepup-section')).toBeNull();
    fireEvent.click(view.getByRole('button', { name: /Advanced/i }));
    expect(view.queryByTestId('settings-level-override')).toBeNull();

    fireEvent.click(view.getByTestId('settings-back-to-roles'));
    fireEvent.click(view.getByTestId('fleet-role-row-consolidation-reviewer'));
    fireEvent.click(view.getByRole('button', { name: /Advanced/i }));
    expect(view.getByTestId('settings-level-override').textContent).toContain('leaf level');

    // Curator allows curator-pipeline and hides Mode when selected; Worker step-up shows afterTries, Reviewer does not.
    fireEvent.click(view.getByTestId('settings-back-to-roles'));
    fireEvent.click(view.getByTestId('fleet-role-row-curator'));
    fireEvent.change(view.getByLabelText('Curator harness'), { target: { value: 'curator-pipeline' } });
    expect(view.queryByLabelText('Curator mode')).toBeNull();
    fireEvent.click(view.getByRole('switch', { name: 'Enable step-up for Curator' }));
    expect(view.getByLabelText('Curator step-up after tries')).toBeTruthy();
    const stepUpHarness = view.getByLabelText('Curator step-up harness') as HTMLSelectElement;
    expect([...stepUpHarness.options].map((o) => o.value)).not.toContain('curator-pipeline');

    fireEvent.click(view.getByTestId('settings-back-to-roles'));
    fireEvent.click(view.getByTestId('fleet-role-row-reviewer'));
    fireEvent.click(view.getByRole('switch', { name: 'Enable step-up for Reviewer' }));
    expect(view.queryByLabelText('Reviewer step-up after tries')).toBeNull();
  });

  it('collapses into Roster->Inspector drill-in at <= 40rem without left rail and passes axe-core with zero violations', async () => {
    const media = {
      matches: true,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    };
    window.matchMedia = ((query: string) =>
      query === '(max-width: 40rem)' ? media : originalMedia(query)) as typeof window.matchMedia;
    stubSettingsBackend();

    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-fleet-table')).toBeTruthy());

    expect(view.getByTestId('settings-panel').getAttribute('data-narrow')).toBe('true');
    expect(view.queryByTestId('sidebar-toggle-settings-left')).toBeNull();
    expect(view.queryByTestId('settings-section-rail')).toBeNull();
    expect(view.queryByTestId('settings-role-editor')).toBeNull();
    expect((await axe.run(view.container)).violations).toEqual([]);

    // Drill into Worker inspector and verify Back to roles + 0 axe violations.
    fireEvent.click(view.getByTestId('fleet-role-row-worker'));
    expect(view.getByTestId('settings-role-editor')).toBeTruthy();
    expect(view.getByTestId('settings-back-to-roles')).toBeTruthy();
    expect((await axe.run(view.container)).violations).toEqual([]);

    fireEvent.click(view.getByTestId('settings-back-to-roles'));
    expect(view.getByTestId('settings-fleet-table')).toBeTruthy();
  });

  it('supports Discard, Reload, custom mode warnings, global defaults, service tier sync, and one-click dependent clears', async () => {
    const backend = stubSettingsBackend({
      validate: (body) => {
        const ops = (body as { operations?: Array<{ path: string[] }> }).operations ?? [];
        const hasModelChange = ops.some((op) => op.path.join('.') === 'orchestration.roles.worker.model');
        return {
          ok: true,
          valid: !hasModelChange,
          hostOnline: true,
          fieldErrors: [],
          catalogErrors: hasModelChange
            ? [{ path: 'orchestration.roles.worker.effort', code: 'effort-not-offered', message: 'Effort invalid for model', severity: 'error' as const }]
            : [],
          catalogWarnings: [],
          dependentClears: hasModelChange
            ? [{ path: 'orchestration.roles.worker.effort', reason: 'Not offered on selected model' }]
            : [],
          deferredExtraArgsConflicts: [],
          diffText: '--- a\n+++ b\n',
          changedPaths: ops.map((op) => op.path.join('.')),
        };
      },
    });
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('fleet-role-row-worker')).toBeTruthy());
    fireEvent.click(view.getByTestId('fleet-role-row-worker'));
    await waitFor(() => expect(view.getByLabelText('Worker effort')).toBeTruthy());

    // Custom mode shows non-blocking warning and Discard reverts unsaved changes.
    fireEvent.change(view.getByLabelText('Worker mode'), { target: { value: '__custom__' } });
    fireEvent.change(view.getByLabelText('Worker custom mode'), { target: { value: 'custom-plan' } });
    fireEvent.click(view.getByRole('button', { name: 'Set mode' }));
    expect(view.getByTestId('settings-custom-mode-warning')).toBeTruthy();
    fireEvent.click(view.getByRole('button', { name: 'Discard' }));
    expect(view.queryByTestId('settings-custom-mode-warning')).toBeNull();
    expect(view.queryByTestId('settings-dirty-count')).toBeNull();

    // Global defaults strip lives on the Agent Roles menu view: return to menu to edit spawn.harness and custom harnesses.
    fireEvent.click(view.getByTestId('settings-back-to-roles'));
    fireEvent.click(view.getByTestId('settings-global-defaults-toggle'));
    fireEvent.change(view.getByLabelText('Default spawn harness'), { target: { value: 'codex' } });
    fireEvent.change(view.getByLabelText('New custom harness ID'), { target: { value: 'my-local' } });
    fireEvent.click(view.getByRole('button', { name: 'Add harness' }));
    expect(view.getByTestId('custom-harnesses-list').textContent).toContain('my-local');
    fireEvent.click(view.getByRole('button', { name: 'Remove custom harness my-local' }));
    expect(view.queryByTestId('custom-harnesses-list')).toBeNull();

    // Reload refetches state from disk and clears dirty state.
    const callsBeforeReload = backend.calls.filter((c) => c.url.startsWith('/api/settings/state')).length;
    fireEvent.click(view.getByRole('button', { name: 'Reload' }));
    await waitFor(() =>
      expect(backend.calls.filter((c) => c.url.startsWith('/api/settings/state')).length).toBeGreaterThan(
        callsBeforeReload,
      ),
    );
    expect(view.queryByTestId('settings-dirty-count')).toBeNull();

    // Validation dependentClears banner offers one-click clear of incompatible fields and closes stale diff.
    fireEvent.click(view.getByTestId('fleet-role-row-worker'));
    await waitFor(() => expect(view.getByLabelText('Worker model')).toBeTruthy());
    fireEvent.change(view.getByLabelText('Worker model'), { target: { value: 'claude-sonnet' } });
    fireEvent.click(view.getByRole('button', { name: 'Review JSON diff' }));
    await waitFor(() => expect(view.getByTestId('settings-validation-errors')).toBeTruthy());
    expect(view.getByTestId('settings-diff-panel')).toBeTruthy();
    fireEvent.click(view.getByRole('button', { name: 'Clear incompatible fields (1)' }));
    expect((view.getByLabelText('Worker effort') as HTMLSelectElement).value).toBe('');
    expect(view.queryByTestId('settings-diff-panel')).toBeNull();
    expect(view.getByRole('button', { name: 'Review JSON diff' }).getAttribute('aria-expanded')).toBe(
      'false',
    );
  });

  it('completes initial state and catalog load under an AbortSignal-honoring fetch in plain and StrictMode renders', async () => {
    const abortedUrls: string[] = [];
    const completedUrls: string[] = [];
    const abortHonoringFetch = vi.fn(
      (input: string, init?: RequestInit) =>
        new Promise<Response>((resolve, reject) => {
          const url = String(input);
          const signal = init?.signal;
          const onAbort = () => {
            abortedUrls.push(url);
            reject(new DOMException('The operation was aborted.', 'AbortError'));
          };
          if (signal?.aborted) {
            onAbort();
            return;
          }
          signal?.addEventListener('abort', onAbort, { once: true });
          window.setTimeout(() => {
            signal?.removeEventListener('abort', onAbort);
            if (signal?.aborted) return;
            completedUrls.push(url);
            if (url.startsWith('/api/settings/state')) {
              resolve(Response.json(sampleState()));
              return;
            }
            if (url === '/api/settings/catalog') {
              resolve(
                Response.json({
                  ok: true,
                  hostOnline: true,
                  agents: SAMPLE_AGENTS,
                  curatorPipelineAgent: SAMPLE_AGENTS[2],
                  roleProfiles: [],
                  roleProfilesReadAt: '2026-12-31T15:00:00Z',
                  catalogOrigin: 'paseo:live',
                  catalogDiscovery: { source: 'fresh', readAt: '2026-12-31T15:00:00Z' },
                  modelOptions: null,
                  error: null,
                }),
              );
              return;
            }
            resolve(Response.json({ ok: false }, { status: 404 }));
          }, 0);
        }),
    );
    vi.stubGlobal('fetch', abortHonoringFetch);

    // Plain render: hidden -> active completes with zero self-aborts.
    const plain = render(<SettingsPanel active={false} />);
    expect(abortHonoringFetch).not.toHaveBeenCalled();
    plain.rerender(<SettingsPanel active={true} />);
    await waitFor(() => expect(plain.getByTestId('settings-fleet-table')).toBeTruthy());
    await waitFor(() => expect(completedUrls).toContain('/api/settings/catalog'));
    expect(abortedUrls).toEqual([]);
    fireEvent.click(plain.getByTestId('fleet-role-row-worker'));
    await waitFor(() => expect(plain.getByLabelText('Worker effort')).toBeTruthy());
    plain.unmount();

    // StrictMode render: recovers cleanly from simulated unmount abort and preserves dirty draft across tab toggles.
    abortedUrls.length = 0;
    completedUrls.length = 0;
    const strict = render(
      <StrictMode>
        <SettingsPanel active={true} />
      </StrictMode>,
    );
    await waitFor(() => expect(strict.getByTestId('settings-fleet-table')).toBeTruthy());
    await waitFor(() => expect(completedUrls).toContain('/api/settings/catalog'));
    fireEvent.click(strict.getByTestId('fleet-role-row-worker'));
    await waitFor(() => expect(strict.getByLabelText('Worker effort')).toBeTruthy());

    fireEvent.change(strict.getByLabelText('Worker effort'), { target: { value: 'max' } });
    const stateCompletedBeforeHide = completedUrls.filter((u) =>
      u.startsWith('/api/settings/state'),
    ).length;
    strict.rerender(
      <StrictMode>
        <SettingsPanel active={false} />
      </StrictMode>,
    );
    strict.rerender(
      <StrictMode>
        <SettingsPanel active={true} />
      </StrictMode>,
    );
    expect((strict.getByLabelText('Worker effort') as HTMLSelectElement).value).toBe('max');
    expect(
      completedUrls.filter((u) => u.startsWith('/api/settings/state')).length,
    ).toBe(stateCompletedBeforeHide);
  });

  it('invalidates the open inline JSON diff on subsequent draft or extraArgs edits and re-validates on the next click', async () => {
    let validateCalls = 0;
    stubSettingsBackend({
      state: () =>
        sampleState({
          preservedExtraArgs: {
            roles: { worker: ['--beta-flag'] },
            rolesPerLevel: {},
            harnesses: {},
          },
        }),
      validate: (body) => {
        validateCalls += 1;
        const ops = (body as { operations?: Array<{ op: string; path: string[]; value?: unknown }> })
          .operations ?? [];
        const paths = ops.map((op) => op.path.join('.'));
        return {
          ok: true,
          valid: true,
          hostOnline: true,
          fieldErrors: [],
          catalogErrors: [],
          catalogWarnings: [],
          dependentClears: [],
          deferredExtraArgsConflicts: [],
          diffText: ops.map((op) => `+ ${op.op} ${op.path.join('.')}`).join('\n'),
          changedPaths: paths,
        };
      },
    });

    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('fleet-role-row-worker')).toBeTruthy());
    fireEvent.click(view.getByTestId('fleet-role-row-worker'));
    await waitFor(() => expect(view.getByLabelText('Worker effort')).toBeTruthy());

    // First edit + open diff.
    fireEvent.change(view.getByLabelText('Worker effort'), { target: { value: 'max' } });
    const diffBtn = view.getByRole('button', { name: 'Review JSON diff' });
    fireEvent.click(diffBtn);
    await waitFor(() => expect(view.getByTestId('settings-diff-panel')).toBeTruthy());
    expect(validateCalls).toBe(1);
    expect(diffBtn.getAttribute('aria-expanded')).toBe('true');
    expect(view.getByTestId('settings-diff-panel').textContent).toContain(
      'orchestration.roles.worker.effort',
    );

    // Subsequent draft edit closes stale diff immediately; single click re-validates fresh ops.
    fireEvent.change(view.getByLabelText('Worker instructions'), {
      target: { value: 'Updated notes.' },
    });
    expect(view.queryByTestId('settings-diff-panel')).toBeNull();
    expect(diffBtn.getAttribute('aria-expanded')).toBe('false');

    fireEvent.click(diffBtn);
    await waitFor(() => expect(view.getByTestId('settings-diff-panel')).toBeTruthy());
    expect(validateCalls).toBe(2);
    expect(view.getByTestId('settings-diff-panel').textContent).toContain(
      'orchestration.roles.worker.notes',
    );

    // Switching off claude and toggling extraArgs removal also closes stale diff; single click re-validates.
    fireEvent.change(view.getByLabelText('Worker harness'), { target: { value: 'codex' } });
    expect(view.queryByTestId('settings-diff-panel')).toBeNull();
    fireEvent.click(diffBtn);
    await waitFor(() => expect(view.getByTestId('settings-diff-panel')).toBeTruthy());
    expect(validateCalls).toBe(3);

    const prompt = view.getByTestId('extra-args-confirm-orchestration.roles.worker.extraArgs');
    fireEvent.click(within(prompt).getByRole('checkbox'));
    expect(view.queryByTestId('settings-diff-panel')).toBeNull();
    expect(diffBtn.getAttribute('aria-expanded')).toBe('false');

    fireEvent.click(diffBtn);
    await waitFor(() => expect(view.getByTestId('settings-diff-panel')).toBeTruthy());
    expect(validateCalls).toBe(4);
    expect(view.getByTestId('settings-diff-panel').textContent).toContain(
      'remove orchestration.roles.worker.extraArgs',
    );
  });

  it('releases the Review JSON diff button and allows immediate re-validation when an edit lands during an in-flight validate', async () => {
    const parkedValidate = () => {
      let resolve!: (value: Response) => void;
      const promise = new Promise<Response>((done) => {
        resolve = done;
      });
      return { promise, resolve };
    };
    const pending: Array<{
      body: Record<string, unknown>;
      deferred: ReturnType<typeof parkedValidate>;
    }> = [];
    const buildValidateReply = (body: Record<string, unknown>) => {
      const ops = (body as { operations?: Array<{ op: string; path: string[] }> }).operations ?? [];
      return Response.json({
        ok: true,
        valid: true,
        hostOnline: true,
        fieldErrors: [],
        catalogErrors: [],
        catalogWarnings: [],
        dependentClears: [],
        deferredExtraArgsConflicts: [],
        diffText: ops.map((op) => `+ ${op.op} ${op.path.join('.')}`).join('\n'),
        changedPaths: ops.map((op) => op.path.join('.')),
      });
    };

    const baseState = sampleState({
      preservedExtraArgs: {
        roles: { worker: ['--beta-flag'] },
        rolesPerLevel: {},
        harnesses: {},
      },
    });
    vi.stubGlobal(
      'fetch',
      vi.fn((input: string, init?: RequestInit) => {
        const url = String(input);
        if (url.startsWith('/api/settings/state')) return Promise.resolve(Response.json(baseState));
        if (url === '/api/settings/catalog') {
          return Promise.resolve(
            Response.json({
              ok: true,
              hostOnline: true,
              agents: SAMPLE_AGENTS,
              curatorPipelineAgent: SAMPLE_AGENTS[2],
              roleProfiles: [],
              roleProfilesReadAt: '2026-12-31T15:00:00Z',
              catalogOrigin: 'paseo:live',
              catalogDiscovery: { source: 'fresh', readAt: '2026-12-31T15:00:00Z' },
              modelOptions: null,
              error: null,
            }),
          );
        }
        if (url === '/api/settings/user/validate') {
          const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
          const deferred = parkedValidate();
          pending.push({ body, deferred });
          return deferred.promise;
        }
        return Promise.resolve(Response.json({ ok: false }, { status: 404 }));
      }),
    );

    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('fleet-role-row-worker')).toBeTruthy());
    fireEvent.click(view.getByTestId('fleet-role-row-worker'));
    await waitFor(() => expect(view.getByLabelText('Worker effort')).toBeTruthy());

    // Start validate #1 while delayed in flight.
    fireEvent.change(view.getByLabelText('Worker effort'), { target: { value: 'max' } });
    fireEvent.click(view.getByRole('button', { name: 'Review JSON diff' }));
    await waitFor(() => expect(pending).toHaveLength(1));
    const busyBtn = view.getByRole('button', { name: 'Validating…' }) as HTMLButtonElement;
    expect(busyBtn.disabled).toBe(true);

    // Edit draft mid-flight -> button immediately unlocks and discarded reply does not lock it or reopen stale diff.
    fireEvent.change(view.getByLabelText('Worker instructions'), {
      target: { value: 'Edited mid-flight.' },
    });
    const unlockedBtn = view.getByRole('button', { name: 'Review JSON diff' }) as HTMLButtonElement;
    expect(unlockedBtn.disabled).toBe(false);
    expect(unlockedBtn.getAttribute('aria-expanded')).toBe('false');

    await act(async () => {
      pending[0].deferred.resolve(buildValidateReply(pending[0].body));
      await Promise.resolve();
    });
    expect(view.queryByTestId('settings-diff-panel')).toBeNull();
    expect((view.getByRole('button', { name: 'Review JSON diff' }) as HTMLButtonElement).disabled).toBe(
      false,
    );
    expect(view.getByRole('button', { name: 'Review JSON diff' }).getAttribute('aria-expanded')).toBe(
      'false',
    );

    // Single click starts fresh validate #2 and displays updated ops.
    fireEvent.click(view.getByRole('button', { name: 'Review JSON diff' }));
    await waitFor(() => expect(pending).toHaveLength(2));
    await act(async () => {
      pending[1].deferred.resolve(buildValidateReply(pending[1].body));
      await Promise.resolve();
    });
    await waitFor(() => expect(view.getByTestId('settings-diff-panel')).toBeTruthy());
    expect(view.getByTestId('settings-diff-panel').textContent).toContain(
      'orchestration.roles.worker.notes',
    );

    // Overlapping race: edit mid-flight #3, immediately start #4 before #3 settles; #3 settling does not prematurely unlock #4.
    fireEvent.change(view.getByLabelText('Worker harness'), { target: { value: 'codex' } });
    fireEvent.click(view.getByRole('button', { name: 'Review JSON diff' }));
    await waitFor(() => expect(pending).toHaveLength(3));
    const prompt = view.getByTestId('extra-args-confirm-orchestration.roles.worker.extraArgs');
    fireEvent.click(within(prompt).getByRole('checkbox'));
    fireEvent.click(view.getByRole('button', { name: 'Review JSON diff' }));
    await waitFor(() => expect(pending).toHaveLength(4));

    await act(async () => {
      pending[2].deferred.resolve(buildValidateReply(pending[2].body));
      await Promise.resolve();
    });
    expect((view.getByRole('button', { name: 'Validating…' }) as HTMLButtonElement).disabled).toBe(true);
    expect(view.queryByTestId('settings-diff-panel')).toBeNull();

    await act(async () => {
      pending[3].deferred.resolve(buildValidateReply(pending[3].body));
      await Promise.resolve();
    });
    await waitFor(() => expect(view.getByTestId('settings-diff-panel')).toBeTruthy());
    expect(view.getByTestId('settings-diff-panel').textContent).toContain(
      'remove orchestration.roles.worker.extraArgs',
    );
    expect((view.getByRole('button', { name: 'Review JSON diff' }) as HTMLButtonElement).disabled).toBe(
      false,
    );
  });
});
