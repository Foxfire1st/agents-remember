import { cleanup, fireEvent, render, waitFor, within } from '@testing-library/react';
import axe from 'axe-core';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { RoleAgentChoice } from '../../data/paseoCatalog';
import type { SettingsStateResponse } from '../../data/settingsApi';
import { dashboardStore } from '../../data/store';
import { SettingsPanel } from './SettingsPanel';

const SAMPLE_AGENTS: RoleAgentChoice[] = [
  {
    id: 'claude',
    label: 'Claude',
    modelsKnown: true,
    modesKnown: true,
    modes: [{ id: 'default', label: 'Default' }],
    defaultModeId: 'default',
    models: [{ id: 'claude-opus', label: 'Claude Opus', isDefault: true }],
  },
  {
    id: 'codex',
    label: 'Codex',
    modelsKnown: true,
    modesKnown: true,
    modes: [{ id: 'auto', label: 'Auto' }],
    defaultModeId: 'auto',
    models: [{ id: 'gpt-5', label: 'GPT-5', isDefault: true }],
  },
];

function secondaryState(overrides: Partial<SettingsStateResponse> = {}): SettingsStateResponse {
  return {
    ok: true,
    userPath: '/home/user/.config/agents-remember/settings.json',
    fileExists: true,
    etag: 'etag-l3-1',
    hostOnline: true,
    hostStatusDetail: null,
    protection: {
      userPath: '/home/user/.config/agents-remember/settings.json',
      fileExists: true,
      fileOpen: false,
      folderOpen: false,
      closeCommand:
        'chmod 444 /home/user/.config/agents-remember/settings.json && chmod 555 /home/user/.config/agents-remember',
      editCommand:
        'chmod u+w /home/user/.config/agents-remember /home/user/.config/agents-remember/settings.json',
    },
    settings: {
      roles: {
        curator: { harness: 'curator-pipeline', model: 'local-qwen' },
      },
      rolesPerLevel: {
        leaf: {
          curator: { model: 'local-qwen' },
        },
      },
      spawn: { harness: 'codex' },
      harnesses: {},
      curatorPipeline: {
        defaultProfile: 'local-qwen',
        profiles: {
          'local-qwen': {
            kind: 'openai_compatible',
            baseUrl: 'http://127.0.0.1:8080/v1',
            model: 'qwen3-coder',
            maxContext: 131_072,
            apiKeyEnv: 'LOCAL_CURATOR_KEY',
            structuredOutput: 'json_schema',
            timeoutSeconds: 300,
          },
          'claude-seat': {
            kind: 'host_seat',
            harness: 'claude',
            model: 'claude-sonnet',
            effort: 'high',
            maxContext: 200_000,
            reuseSession: true,
            harnessOverheadTokens: 32_768,
            timeoutSeconds: 300,
          },
        },
      },
      loops: { defaults: { maxRounds: 5 } },
      roleMessageLimit: 1000,
      landing: { commitCheckTimeoutSeconds: 900 },
      qualityGate: { masterFullCheck: false },
    },
    preservedExtraArgs: {
      roles: { worker: ['--max-turns'] },
      rolesPerLevel: {},
      harnesses: {},
    },
    preservedTopLevelKeys: ['$comment', 'languages', 'version'],
    preservedDeferredKeys: [
      'orchestration.concurrency',
      'orchestration.gateDelegation',
      'orchestration.loops.defaults.reviewerReuse',
    ],
    unusedKeys: ['orchestration.agentNotifier', 'orchestration.roles.strategist'],
    loadError: null,
    repoId: null,
    availableRepos: ['agents-remember'],
    provenance: { repoOverrides: { source: null, fields: {} } },
    appSettings: {
      configPath: '/home/user/.config/agents-remember/agents-remember-settings.json',
      coordinationRoot: '/home/user/projects/ar-coordination',
      workspaceRoot: '/home/user/projects',
      repositories: ['agents-remember', 'rh-proof-skeleton'],
      dashboard: { autoStart: true, port: 8765 },
      toolLog: {
        keepDays: 14,
        maxBytes: 268_435_456,
        enclosureMaxBytes: 67_108_864,
      },
      paseoRuntime: {
        installPrefix: '/opt/paseo',
        home: '/home/user/.paseo',
        listen: '127.0.0.1:6767',
        embed: [
          {
            dashboardOrigin: 'http://127.0.0.1:8765',
            frameBaseUrl: 'http://127.0.0.1:6767/ui',
          },
        ],
        providers: {
          codex: { envKeys: ['CUSTOM_SECRET', 'OPENAI_API_KEY'], redacted: true },
        },
        redacted: true,
      },
      redacted: true,
    },
    writeToken: 'runtime-token-l3-xyz',
    ...overrides,
  };
}

function stubBackend(stateFactory: () => SettingsStateResponse = () => secondaryState()) {
  const calls: Array<{ url: string; method: string; body?: Record<string, unknown> }> = [];
  const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
    calls.push({ url, method, body });

    if (url.startsWith('/api/settings/state')) return Response.json(stateFactory());
    if (url === '/api/settings/catalog') {
      const current = stateFactory();
      return Response.json({
        ok: true,
        hostOnline: current.hostOnline,
        agents: SAMPLE_AGENTS,
        curatorPipelineAgent: null,
        roleProfiles: [],
        roleProfilesReadAt: null,
        catalogOrigin: current.hostOnline ? 'paseo:live' : 'paseo:saved',
        catalogDiscovery: {
          source: current.hostOnline ? 'fresh' : 'saved',
          readAt: '2026-12-31T16:00:00Z',
        },
        modelOptions: null,
        error: null,
      });
    }
    if (url === '/api/settings/user') {
      const next = stateFactory();
      next.etag = 'etag-l3-2';
      return Response.json({
        ok: true,
        saved: true,
        etag: 'etag-l3-2',
        state: next,
        durabilityWarning: null,
        protectionRestoreError: null,
      });
    }
    return Response.json({ ok: false }, { status: 404 });
  });
  vi.stubGlobal('fetch', fetchMock);
  return { calls };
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

describe('SettingsPanel secondary sections (Curator Pipeline, Workflow & Quality Gates, Installation)', () => {
  it('supports Curator Pipeline CRUD, live effective_max_tokens, apiKeyEnv/extraBody validation, host_seat note, and copyable CLI --check', async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });
    const backend = stubBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-nav-curator-pipeline')).toBeTruthy());

    fireEvent.click(view.getByTestId('settings-nav-curator-pipeline'));
    expect(view.getByTestId('settings-curator-pipeline-section')).toBeTruthy();

    // Select local-qwen openai_compatible profile and check live effective_max_tokens + CLI command.
    fireEvent.click(view.getByTestId('curator-profile-select-local-qwen'));
    expect(view.getByTestId('curator-effective-max-tokens').textContent).toContain('65,536');
    expect(view.getByTestId('curator-cli-check-command').textContent).toBe(
      'agents-remember curate --check --profile local-qwen',
    );
    fireEvent.click(
      within(view.getByTestId('curator-profile-editor')).getByRole('button', {
        name: 'Copy command',
      }),
    );
    expect(writeText).toHaveBeenCalledWith('agents-remember curate --check --profile local-qwen');

    // Lowering maxContext below 77,824 switches auto effective_max_tokens to 16,384; too small fails closed.
    fireEvent.change(view.getByLabelText('Profile maxContext'), { target: { value: '32768' } });
    expect(view.getByTestId('curator-effective-max-tokens').textContent).toContain('16,384');
    fireEvent.change(view.getByLabelText('Profile maxContext'), { target: { value: '20000' } });
    expect(view.getByTestId('curator-prompt-budget-error')).toBeTruthy();
    fireEvent.change(view.getByLabelText('Profile maxContext'), { target: { value: '131072' } });

    // apiKeyEnv rejects inline secret and blocks Save until valid env var name is restored.
    fireEvent.change(view.getByLabelText('Profile apiKeyEnv'), {
      target: { value: 'sk-inline-secret-123' },
    });
    expect(view.getByTestId('curator-apikeyenv-error')).toBeTruthy();
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(view.getByLabelText('Profile apiKeyEnv'), {
      target: { value: 'MY_CURATOR_API_KEY' },
    });
    expect(view.queryByTestId('curator-apikeyenv-error')).toBeNull();

    // extraBody lives in collapsed Advanced and validates JSON object (rejects arrays), accepts object.
    fireEvent.click(view.getByTestId('curator-profile-advanced-toggle'));
    fireEvent.change(view.getByLabelText('Profile extraBody JSON'), { target: { value: '[1, 2]' } });
    expect(view.getByTestId('curator-extrabody-error')).toBeTruthy();
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(view.getByLabelText('Profile extraBody JSON'), {
      target: { value: '{"temperature": 0.1}' },
    });
    expect(view.queryByTestId('curator-extrabody-error')).toBeNull();
    fireEvent.change(view.getByLabelText('Profile structuredOutput'), {
      target: { value: 'json_object' },
    });

    // host_seat profile shows claude on pinned Paseo 0.17.4 note, warns on non-claude, and toggles reuseSession.
    fireEvent.click(view.getByTestId('curator-profile-select-claude-seat'));
    expect(view.getByTestId('curator-profile-editor').textContent).toContain('0.17.4');
    fireEvent.change(view.getByLabelText('Profile harness'), { target: { value: 'codex' } });
    expect(view.getByTestId('curator-host-seat-harness-warning')).toBeTruthy();
    fireEvent.change(view.getByLabelText('Profile harness'), { target: { value: 'claude' } });
    expect(view.queryByTestId('curator-host-seat-harness-warning')).toBeNull();
    const reuseSwitch = view.getByRole('switch', { name: 'Reuse host_seat session' });
    expect(reuseSwitch.getAttribute('aria-checked')).toBe('true');
    fireEvent.click(reuseSwitch);
    expect(reuseSwitch.getAttribute('aria-checked')).toBe('false');

    // Add a new profile with a space in its ID and verify shell-quoted CLI command.
    fireEvent.change(view.getByLabelText('New curator profile ID'), {
      target: { value: 'my profile' },
    });
    fireEvent.click(view.getByRole('button', { name: 'Add profile' }));
    expect(view.getByTestId('curator-cli-check-command').textContent).toBe(
      "agents-remember curate --check --profile 'my profile'",
    );

    // Zero outbound browser preflight calls ever made.
    expect(backend.calls.some((call) => call.url.includes('preflight'))).toBe(false);

    // Save emits exact non-null ops.
    fireEvent.click(view.getByRole('button', { name: /^Save/ }));
    await waitFor(() => expect(view.getByTestId('settings-save-notice')).toBeTruthy());
    const saveCall = backend.calls.find((call) => call.url === '/api/settings/user');
    expect(saveCall?.body?.operations).toContainEqual({
      op: 'set',
      path: ['orchestration', 'curatorPipeline', 'profiles', 'local-qwen', 'apiKeyEnv'],
      value: 'MY_CURATOR_API_KEY',
    });
    expect(saveCall?.body?.operations).toContainEqual({
      op: 'set',
      path: ['orchestration', 'curatorPipeline', 'profiles', 'local-qwen', 'extraBody'],
      value: { temperature: 0.1 },
    });
    expect(saveCall?.body?.operations).toContainEqual({
      op: 'set',
      path: ['orchestration', 'curatorPipeline', 'profiles', 'claude-seat', 'reuseSession'],
      value: false,
    });
  });

  it('enforces Curator Pipeline referential integrity guard on rename and delete with atomic updates', async () => {
    const backend = stubBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-nav-curator-pipeline')).toBeTruthy());
    fireEvent.click(view.getByTestId('settings-nav-curator-pipeline'));
    fireEvent.click(view.getByTestId('curator-profile-select-local-qwen'));

    // Rename guard blocks plain rename while 3 references exist and offers atomic update.
    fireEvent.click(view.getByRole('button', { name: 'Rename' }));
    const renameGuard = view.getByTestId('curator-ref-guard-rename');
    expect(renameGuard.textContent).toContain('orchestration.curatorPipeline.defaultProfile');
    expect(renameGuard.textContent).toContain('orchestration.roles.curator.model');
    expect(renameGuard.textContent).toContain('orchestration.rolesPerLevel.leaf.curator.model');

    fireEvent.change(view.getByLabelText('Renamed profile ID'), {
      target: { value: 'local-qwen-v2' },
    });
    const renameBtn = view.getByRole('button', { name: 'Rename & update references' }) as HTMLButtonElement;
    expect(renameBtn.disabled).toBe(true);
    fireEvent.click(within(renameGuard).getByRole('checkbox'));
    expect(renameBtn.disabled).toBe(false);
    fireEvent.click(renameBtn);

    // Now delete guard triggers on local-qwen-v2 and reassigns references atomically to claude-seat.
    fireEvent.click(view.getByRole('button', { name: 'Delete' }));
    const deleteGuard = view.getByTestId('curator-ref-guard-delete');
    expect(deleteGuard.textContent).toContain('orchestration.curatorPipeline.defaultProfile');
    const deleteBtn = view.getByRole('button', { name: 'Delete & update references' }) as HTMLButtonElement;
    expect(deleteBtn.disabled).toBe(true);
    fireEvent.change(view.getByLabelText('Delete profile reference resolution'), {
      target: { value: 'claude-seat' },
    });
    fireEvent.click(within(deleteGuard).getByRole('checkbox'));
    expect(deleteBtn.disabled).toBe(false);
    fireEvent.click(deleteBtn);

    // Save emits atomic removal + reassigned references.
    fireEvent.click(view.getByRole('button', { name: /^Save/ }));
    await waitFor(() => expect(view.getByTestId('settings-save-notice')).toBeTruthy());
    const saveCall = backend.calls.find((call) => call.url === '/api/settings/user');
    const ops = (saveCall?.body?.operations ?? []) as Array<{ op: string; path: string[]; value?: unknown }>;
    expect(ops).toContainEqual({
      op: 'remove',
      path: ['orchestration', 'curatorPipeline', 'profiles', 'local-qwen'],
    });
    expect(ops).toContainEqual({
      op: 'set',
      path: ['orchestration', 'curatorPipeline', 'defaultProfile'],
      value: 'claude-seat',
    });
    expect(ops).toContainEqual({
      op: 'set',
      path: ['orchestration', 'roles', 'curator', 'model'],
      value: 'claude-seat',
    });
    expect(ops).toContainEqual({
      op: 'set',
      path: ['orchestration', 'rolesPerLevel', 'leaf', 'curator', 'model'],
      value: 'claude-seat',
    });
  });

  it('edits Workflow & Quality Gates with GiB readout and discloses preserved inert/deferred keys read-only', async () => {
    const backend = stubBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-nav-workflow')).toBeTruthy());
    fireEvent.click(view.getByTestId('settings-nav-workflow'));

    // Non-vacuous local error gating: enable Save with a valid edit first, then verify invalid maxRounds disables Save.
    fireEvent.change(view.getByLabelText('Role message character limit'), {
      target: { value: '1500' },
    });
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(false);
    fireEvent.change(view.getByLabelText('Max review rounds'), { target: { value: '0' } });
    expect(view.getByTestId('workflow-error-maxRounds')).toBeTruthy();
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(true);

    // Valid edits + GiB readout restore Save enablement.
    fireEvent.change(view.getByLabelText('Max review rounds'), { target: { value: '7' } });
    expect(view.queryByTestId('workflow-error-maxRounds')).toBeNull();
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(false);
    fireEvent.change(view.getByLabelText('Commit check timeout seconds'), {
      target: { value: '1200' },
    });
    const fullCheckSwitch = view.getByRole('switch', { name: 'Master full-check gate' });
    expect(fullCheckSwitch.getAttribute('aria-checked')).toBe('false');
    fireEvent.click(fullCheckSwitch);
    expect(fullCheckSwitch.getAttribute('aria-checked')).toBe('true');

    fireEvent.change(view.getByLabelText('Quality gate memory cap in bytes'), {
      target: { value: '8589934592' },
    });
    expect(view.getByTestId('quality-gate-memory-cap-readout').textContent).toContain('8.00 GiB');

    // Preserved keys disclosure card lists top-level, deferred, extraArgs, and unused keys with zero editable inputs.
    const preserved = view.getByTestId('settings-preserved-keys-section');
    expect(preserved.textContent).toContain('languages');
    expect(preserved.textContent).toContain('$comment');
    expect(preserved.textContent).toContain('orchestration.gateDelegation');
    expect(preserved.textContent).toContain('orchestration.concurrency');
    expect(preserved.textContent).toContain('orchestration.roles.worker.extraArgs');
    expect(preserved.textContent).toContain('orchestration.agentNotifier');
    expect(preserved.querySelectorAll('input, select, textarea')).toHaveLength(0);

    fireEvent.click(view.getByRole('button', { name: /^Save/ }));
    await waitFor(() => expect(view.getByTestId('settings-save-notice')).toBeTruthy());
    const saveCall = backend.calls.find((call) => call.url === '/api/settings/user');
    expect(saveCall?.body?.operations).toEqual([
      { op: 'set', path: ['orchestration', 'loops', 'defaults', 'maxRounds'], value: 7 },
      { op: 'set', path: ['orchestration', 'roleMessageLimit'], value: 1500 },
      { op: 'set', path: ['orchestration', 'landing', 'commitCheckTimeoutSeconds'], value: 1200 },
      { op: 'set', path: ['orchestration', 'qualityGate', 'masterFullCheck'], value: true },
      { op: 'set', path: ['orchestration', 'qualityGate', 'memoryCapBytes'], value: 8_589_934_592 },
    ]);
  });

  it('renders strictly read-only redacted Installation summary, protection status, and copyable commands', async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });
    stubBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-nav-installation')).toBeTruthy());
    fireEvent.click(view.getByTestId('settings-nav-installation'));

    const install = view.getByTestId('settings-installation-section');
    expect(install.textContent).toContain('agents-remember-settings.json');
    expect(install.textContent).toContain('/home/user/projects/ar-coordination');
    expect(install.textContent).toContain('rh-proof-skeleton');
    expect(install.textContent).toContain('8765');
    expect(install.textContent).toContain('127.0.0.1:6767');
    expect(install.querySelectorAll('input, select, textarea')).toHaveLength(0);

    const provider = view.getByTestId('installation-provider-codex');
    expect(provider.textContent).toContain('OPENAI_API_KEY');
    expect(provider.textContent).toContain('CUSTOM_SECRET');
    expect(provider.textContent).toContain('redacted');

    const protection = view.getByTestId('settings-protection-section');
    expect(protection.textContent).toContain('Closed at rest (444/555)');
    expect(protection.textContent).toContain('POST /api/settings/user');
    expect(protection.textContent).toContain('server_info.openUserSettings');
    expect(view.getByTestId('installation-close-command').textContent).toContain('chmod 444');
    expect(view.getByTestId('installation-edit-command').textContent).toContain('chmod u+w');

    fireEvent.click(view.getByRole('button', { name: 'Copy Close Protection Command' }));
    await waitFor(() =>
      expect(view.getByRole('button', { name: 'Copy Close Protection Command' }).textContent).toBe(
        'Copied',
      ),
    );
    expect(writeText).toHaveBeenCalledWith(expect.stringContaining('chmod 444'));
    fireEvent.click(view.getByRole('button', { name: 'Copy Manual Edit Unlock Command' }));
    await waitFor(() =>
      expect(
        view.getByRole('button', { name: 'Copy Manual Edit Unlock Command' }).textContent,
      ).toBe('Copied'),
    );
    expect(writeText).toHaveBeenCalledWith(expect.stringContaining('chmod u+w'));
  });

  it('supports keyboard section navigation, locks all editable sections when host is offline, collapses at <=40rem, and passes axe-core across all secondary sections', async () => {
    const media = {
      matches: true,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    };
    window.matchMedia = ((query: string) =>
      query === '(max-width: 40rem)' ? media : originalMedia(query)) as typeof window.matchMedia;
    stubBackend(() => secondaryState({ hostOnline: false, hostStatusDetail: 'host stopped' }));

    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-offline-banner')).toBeTruthy());
    expect(view.getByTestId('settings-panel').getAttribute('data-narrow')).toBe('true');

    // Keyboard navigation across the 4 section buttons.
    const rolesNav = view.getByTestId('settings-nav-roles');
    rolesNav.focus();
    fireEvent.keyDown(rolesNav, { key: 'ArrowDown' });
    expect(view.getByTestId('settings-curator-pipeline-section')).toBeTruthy();
    expect(document.activeElement).toBe(view.getByTestId('settings-nav-curator-pipeline'));

    // Offline lock disables Curator Pipeline controls and passes axe-core.
    expect((view.getByLabelText('Default curator pipeline profile') as HTMLSelectElement).disabled).toBe(
      true,
    );
    expect((view.getByLabelText('New curator profile ID') as HTMLInputElement).disabled).toBe(true);
    expect((await axe.run(view.container)).violations).toEqual([]);

    // ArrowDown -> Workflow & Quality Gates: all controls disabled offline + 0 axe violations.
    fireEvent.keyDown(view.getByTestId('settings-nav-curator-pipeline'), { key: 'ArrowDown' });
    expect(view.getByTestId('settings-workflow-section')).toBeTruthy();
    expect((view.getByLabelText('Max review rounds') as HTMLInputElement).disabled).toBe(true);
    expect(
      (view.getByRole('switch', { name: 'Master full-check gate' }) as HTMLButtonElement).disabled,
    ).toBe(true);
    expect((await axe.run(view.container)).violations).toEqual([]);

    // End -> Installation (Read-Only): still readable & copyable offline + 0 axe violations.
    fireEvent.keyDown(view.getByTestId('settings-nav-workflow'), { key: 'End' });
    expect(view.getByTestId('settings-installation-section')).toBeTruthy();
    expect(
      (view.getByRole('button', { name: 'Copy Close Protection Command' }) as HTMLButtonElement)
        .disabled,
    ).toBe(false);
    expect((await axe.run(view.container)).violations).toEqual([]);

    // Home -> Agent Roles.
    fireEvent.keyDown(view.getByTestId('settings-nav-installation'), { key: 'Home' });
    expect(view.getByTestId('settings-fleet-table')).toBeTruthy();
  });

  it('keeps local validation gating consistent across dirty-0, section/profile switches, and Discard/Reload, and resets profile action drawers', async () => {
    stubBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-nav-workflow')).toBeTruthy());

    // 1. Workflow invalid input blocks Save across section switches and dirtyCount === 0, then resets cleanly on Discard.
    fireEvent.click(view.getByTestId('settings-nav-workflow'));
    fireEvent.change(view.getByLabelText('Role message character limit'), {
      target: { value: '1500' },
    });
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(false);
    fireEvent.change(view.getByLabelText('Max review rounds'), { target: { value: '0' } });
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(view.getByTestId('settings-nav-roles'));
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(view.getByTestId('settings-nav-workflow'));
    expect((view.getByLabelText('Max review rounds') as HTMLInputElement).value).toBe('0');
    expect(view.getByTestId('workflow-error-maxRounds')).toBeTruthy();

    // Reverting the sibling edit to dirtyCount === 0 does not wipe the invalid input or re-enable Save.
    fireEvent.change(view.getByLabelText('Role message character limit'), {
      target: { value: '1000' },
    });
    expect((view.getByLabelText('Max review rounds') as HTMLInputElement).value).toBe('0');
    fireEvent.change(view.getByLabelText('Commit check timeout seconds'), {
      target: { value: '1200' },
    });
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(true);

    // Clicking Discard resets raw text + error alert and allows subsequent valid edits to enable Save.
    fireEvent.click(view.getByRole('button', { name: 'Discard' }));
    expect((view.getByLabelText('Max review rounds') as HTMLInputElement).value).toBe('5');
    expect(view.queryByTestId('workflow-error-maxRounds')).toBeNull();
    fireEvent.change(view.getByLabelText('Role message character limit'), {
      target: { value: '1500' },
    });
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(false);

    // 2. Curator extraBody invalid input blocks Save across profile switches and resets cleanly on Discard.
    fireEvent.click(view.getByTestId('settings-nav-curator-pipeline'));
    fireEvent.click(view.getByTestId('curator-profile-select-local-qwen'));
    fireEvent.click(view.getByTestId('curator-profile-advanced-toggle'));
    fireEvent.change(view.getByLabelText('Profile extraBody JSON'), { target: { value: '[1, 2]' } });
    expect(view.getByTestId('curator-extrabody-error')).toBeTruthy();
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(view.getByTestId('curator-profile-select-claude-seat'));
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(view.getByTestId('curator-profile-select-local-qwen'));
    expect((view.getByLabelText('Profile extraBody JSON') as HTMLTextAreaElement).value).toBe('[1, 2]');
    fireEvent.click(view.getByRole('button', { name: 'Discard' }));
    expect(view.queryByTestId('curator-extrabody-error')).toBeNull();
    fireEvent.click(view.getByTestId('curator-profile-advanced-toggle'));
    expect((view.getByLabelText('Profile extraBody JSON') as HTMLTextAreaElement).value).toBe('');

    // 3. Adding an unsaved profile, opening Delete, and clicking Discard closes the drawer instead of shifting target.
    fireEvent.change(view.getByLabelText('New curator profile ID'), {
      target: { value: 'zzz-temp' },
    });
    fireEvent.click(view.getByRole('button', { name: 'Add profile' }));
    fireEvent.click(view.getByRole('button', { name: 'Delete' }));
    expect(view.getByTestId('curator-delete-panel').textContent).toContain('zzz-temp');
    fireEvent.click(view.getByRole('button', { name: 'Discard' }));
    expect(view.queryByTestId('curator-delete-panel')).toBeNull();
  });
});
