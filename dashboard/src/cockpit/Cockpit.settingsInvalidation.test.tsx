import { act, cleanup, fireEvent, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { dashboardStore } from '../data/store';
import { GALLERY } from '../dev/fixtures';
import { CockpitShell } from './Cockpit';
import { forgetRememberedRoleDefaults, rememberedRoleDefaults } from './launcherDefaultsMemory';
import { RoleChatsPane } from './RoleChats';
import { tasklessRequestStorageKey } from './roleLaunchModel';

const AGENTS = [
  {
    id: 'codex',
    label: 'Codex',
    modelsKnown: true,
    modesKnown: true,
    modes: [{ id: 'auto', label: 'Auto' }],
    models: [
      {
        id: 'gpt-a',
        label: 'GPT A',
        isDefault: true,
        efforts: [{ id: 'high', label: 'High' }],
        features: [
          {
            id: 'service_tier',
            label: 'Speed',
            type: 'select',
            value: 'normal',
            options: [{ id: 'priority', label: 'Fast' }],
            permissionBearing: false,
          },
        ],
        discovery: {
          efforts: { source: 'fresh', readAt: '2026-12-31T15:00:00Z' },
          features: { source: 'fresh', readAt: '2026-12-31T15:00:00Z' },
          serviceTiers: { source: 'fresh', readAt: '2026-12-31T15:00:00Z' },
        },
      },
      {
        id: 'gpt-b',
        label: 'GPT B',
        efforts: [{ id: 'high', label: 'High' }],
        features: [
          {
            id: 'service_tier',
            label: 'Speed',
            type: 'select',
            value: 'priority',
            options: [{ id: 'priority', label: 'Fast' }],
            permissionBearing: false,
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
];

function parked<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

beforeEach(() => {
  vi.stubGlobal('CSS', { escape: (value: string) => value });
  sessionStorage.clear();
  forgetRememberedRoleDefaults();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  dashboardStore.getState().reset();
  window.localStorage.clear();
  window.sessionStorage.clear();
  forgetRememberedRoleDefaults();
});

describe('Settings save cross-tab RoleChatsPane invalidation', () => {
  it('preserves Settings drafts across tab switches, saves, invalidates remembered defaults, and refreshes Chats without reload', async () => {
    let savedArchitectModel = 'gpt-a';
    let roleOptionsCalls = 0;

    const settingsState = () => ({
      ok: true,
      userPath: '/home/user/.config/agents-remember/settings.json',
      fileExists: true,
      etag: savedArchitectModel === 'gpt-a' ? 'etag-1' : 'etag-2',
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
        roles: { architect: { harness: 'codex', model: savedArchitectModel } },
        rolesPerLevel: {},
        spawn: {},
        harnesses: {},
        curatorPipeline: {},
        loops: { defaults: {} },
        roleMessageLimit: null,
        landing: {},
        qualityGate: {},
      },
      preservedExtraArgs: { roles: {}, rolesPerLevel: {}, harnesses: {} },
      preservedTopLevelKeys: [],
      unusedKeys: [],
      loadError: null,
      repoId: null,
      availableRepos: [],
      provenance: { repoOverrides: { source: null, fields: {} }, hostProfiles: { readAt: null, roles: {} } },
      writeToken: 'tok-live',
    });

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        if (url === '/api/role-launch/options') {
          if (body.modelId) {
            return Response.json({
              modelOptions: {
                agentId: body.agentId,
                modelId: body.modelId,
                features: AGENTS[0].models[0].features,
                serviceTiers: [{ id: 'priority', label: 'Fast' }],
                discovery: {
                  features: { source: 'fresh', readAt: null },
                  serviceTiers: { source: 'fresh', readAt: null },
                },
              },
            });
          }
          roleOptionsCalls += 1;
          return Response.json({
            roleDefaults: { agent: 'codex', model: savedArchitectModel, available: true },
            agents: AGENTS,
            executions: [],
          });
        }
        if (url === '/api/settings/state') return Response.json(settingsState());
        if (url === '/api/settings/catalog') {
          return Response.json({
            ok: true,
            hostOnline: true,
            agents: AGENTS,
            curatorPipelineAgent: null,
            roleProfiles: [],
            roleProfilesReadAt: null,
            catalogOrigin: 'paseo:live',
            catalogDiscovery: { source: 'fresh', readAt: '2026-12-31T15:00:00Z' },
            modelOptions: null,
            error: null,
          });
        }
        if (url === '/api/settings/user') {
          savedArchitectModel = 'gpt-b';
          return Response.json({
            ok: true,
            saved: true,
            etag: 'etag-2',
            state: settingsState(),
            durabilityWarning: null,
            protectionRestoreError: null,
          });
        }
        return Response.json({ available: false }, { status: 503 });
      }),
    );

    const fixture = GALLERY.find((entry) => entry.name === 'engine-fleet')!;
    dashboardStore.getState().applySnapshot(fixture.projection);
    const view = render(<CockpitShell initialView="chats" />);

    // Initial Chats load shows GPT A as default and remembers it.
    await waitFor(() =>
      expect(
        (view.getByLabelText('Role model override') as HTMLSelectElement).options[0]?.textContent,
      ).toContain('GPT A · default'),
    );
    expect(rememberedRoleDefaults({ role: 'architect' })?.model).toBe('gpt-a');

    // Switch to Settings tab and edit Architect model to GPT B.
    fireEvent.click(view.getByRole('radio', { name: 'Settings' }));
    await waitFor(() => expect(view.getByTestId('fleet-role-row-architect')).toBeTruthy());
    fireEvent.click(view.getByTestId('fleet-role-row-architect'));
    fireEvent.change(view.getByLabelText('Architect model'), { target: { value: 'gpt-b' } });

    // Switch away to Operations and back to Settings -> dirty draft survives.
    fireEvent.click(view.getByRole('radio', { name: 'Operations' }));
    fireEvent.click(view.getByRole('radio', { name: 'Settings' }));
    expect((view.getByLabelText('Architect model') as HTMLSelectElement).value).toBe('gpt-b');

    // Save in Settings -> forgets remembered defaults and bumps settingsRevision.
    const callsBeforeSave = roleOptionsCalls;
    fireEvent.click(view.getByRole('button', { name: /^Save/ }));
    await waitFor(() => expect(view.getByTestId('settings-save-notice')).toBeTruthy());
    expect(rememberedRoleDefaults({ role: 'architect' })).toBeUndefined();
    expect(dashboardStore.getState().settingsRevision).toBe(1);
    // Hidden Chats did not fetch while inactive.
    expect(roleOptionsCalls).toBe(callsBeforeSave);

    // Switch back to Chats -> refreshes immediately and displays GPT B default without reload.
    fireEvent.click(view.getByRole('radio', { name: 'Chats' }));
    await waitFor(() =>
      expect(
        (view.getByLabelText('Role model override') as HTMLSelectElement).options[0]?.textContent,
      ).toContain('GPT B · default'),
    );
    expect(roleOptionsCalls).toBeGreaterThan(callsBeforeSave);
  });

  it('drops stale in-flight options replies across settingsRevision while preserving user overrides, active requests, and receipts', async () => {
    const staleOptions = parked<Response>();
    const freshOptions = parked<Response>();
    let optionsCount = 0;

    sessionStorage.setItem(
      tasklessRequestStorageKey('architect'),
      JSON.stringify({ requestId: 'req-live-1' }),
    );

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: string, init?: RequestInit) => {
        const url = String(input);
        const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
        if (url === '/api/role-launch/options') {
          if (body.modelId) {
            return Response.json({
              modelOptions: {
                agentId: body.agentId,
                modelId: body.modelId,
                features: AGENTS[0].models[0].features,
                serviceTiers: [{ id: 'priority', label: 'Fast' }],
                discovery: {
                  features: { source: 'fresh', readAt: null },
                  serviceTiers: { source: 'fresh', readAt: null },
                },
              },
            });
          }
          optionsCount += 1;
          if (optionsCount === 1) {
            return Response.json({
              roleDefaults: { agent: 'codex', model: 'gpt-a', available: true },
              agents: AGENTS,
              executions: [
                {
                  status: 'completed',
                  requestId: 'req-live-1',
                  canStart: true,
                  canRevive: false,
                  result: { summary: 'Done' },
                },
              ],
            });
          }
          if (optionsCount === 2) return staleOptions.promise;
          return freshOptions.promise;
        }
        if (url === '/api/role-launch/result') {
          return Response.json({
            status: 'completed',
            requestId: 'req-live-1',
            canStart: true,
            canRevive: false,
            result: { summary: 'Done' },
          });
        }
        return Response.json({ available: false }, { status: 503 });
      }),
    );

    const view = render(<RoleChatsPane active={true} tasks={[]} />);
    await waitFor(() =>
      expect(view.getByRole('button', { name: 'Refresh role result' })).toBeTruthy(),
    );

    // User picks an explicit model override.
    fireEvent.change(view.getByLabelText('Role model override'), { target: { value: 'gpt-b' } });
    expect((view.getByLabelText('Role model override') as HTMLSelectElement).value).toBe('gpt-b');

    // Trigger an in-flight options read (generation 2), then bump settingsRevision before it resolves.
    fireEvent.click(view.getByRole('button', { name: 'Refresh role agents' }));
    await waitFor(() => expect(optionsCount).toBe(2));

    act(() => {
      dashboardStore.getState().bumpSettingsRevision();
    });
    await waitFor(() => expect(optionsCount).toBe(3));

    // Resolving the stale pre-save reply must be ignored; fresh reply applies.
    await act(async () => {
      staleOptions.resolve(
        Response.json({
          roleDefaults: { agent: 'codex', model: 'gpt-a', available: true },
          agents: AGENTS,
          executions: [],
        }),
      );
      await Promise.resolve();
    });

    await act(async () => {
      freshOptions.resolve(
        Response.json({
          roleDefaults: { agent: 'codex', model: 'gpt-b', available: true },
          agents: AGENTS,
          executions: [],
        }),
      );
      await Promise.resolve();
    });

    await waitFor(() =>
      expect(
        (view.getByLabelText('Role model override') as HTMLSelectElement).options[0]?.textContent,
      ).toContain('GPT B · default'),
    );
    // Explicit user override AND existing receipt Result button both survived intact.
    expect((view.getByLabelText('Role model override') as HTMLSelectElement).value).toBe('gpt-b');
    expect(view.getByRole('button', { name: 'Refresh role result' })).toBeTruthy();
  });
});
