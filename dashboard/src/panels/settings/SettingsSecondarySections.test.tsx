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
    // Resting state hides both the profile inspector drawer and the add-profile form until clicked.
    expect(view.queryByTestId('curator-profile-editor')).toBeNull();
    expect(view.queryByTestId('curator-add-profile-form')).toBeNull();

    // Select local-qwen openai_compatible profile and check live effective_max_tokens + CLI command + zero eyebrow kicker.
    fireEvent.click(view.getByTestId('curator-profile-select-local-qwen'));
    expect(view.getByTestId('curator-profile-editor').textContent).not.toContain('Profile Inspector');
    expect(view.getByTestId('curator-profile-editor').textContent).not.toContain('PROFILE INSPECTOR');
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
    fireEvent.click(view.getByTestId('curator-back-to-profiles'));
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

    // Return to menu, add a new profile with a space in its ID via collapsed "+ Add profile" toggle, and verify shell-quoted CLI command.
    fireEvent.click(view.getByTestId('curator-back-to-profiles'));
    fireEvent.click(view.getByTestId('curator-add-profile-toggle'));
    fireEvent.change(view.getByLabelText('New curator profile ID'), {
      target: { value: 'my profile' },
    });
    fireEvent.click(view.getByRole('button', { name: 'Add profile' }));
    expect(view.getByTestId('curator-cli-check-command').textContent).toBe(
      "agents-remember curate --check --profile 'my profile'",
    );

    // Returning from Curator detail via Escape restores the menu and focuses the triggering row.
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(view.queryByTestId('curator-profile-editor')).toBeNull();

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

    // Preserved keys disclosure starts collapsed by default; expanding lists top-level, deferred, extraArgs, and unused keys with zero editable inputs.
    const preserved = view.getByTestId('settings-preserved-keys-section');
    expect(view.queryByTestId('settings-preserved-keys-body')).toBeNull();
    fireEvent.click(view.getByTestId('settings-preserved-keys-toggle'));
    expect(view.getByTestId('settings-preserved-keys-body')).toBeTruthy();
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

    const installColumn = view.getByTestId('settings-installation-column');
    const install = view.getByTestId('settings-installation-section');
    expect(install.textContent).toContain('agents-remember-settings.json');
    expect(install.textContent).toContain('/home/user/projects/ar-coordination');
    expect(install.textContent).toContain('rh-proof-skeleton');
    expect(install.textContent).toContain('8765');
    expect(view.getByTestId('installation-paseo-runtime').textContent).toContain('127.0.0.1:6767');
    expect(installColumn.querySelectorAll('input, select, textarea')).toHaveLength(0);

    const providersSection = view.getByTestId('installation-providers-section');
    expect(providersSection.textContent).toContain('Redacted');
    const provider = view.getByTestId('installation-provider-codex');
    expect(provider.textContent).toContain('OPENAI_API_KEY');
    expect(provider.textContent).toContain('CUSTOM_SECRET');
    expect(provider.textContent).not.toContain('redacted');

    const protection = view.getByTestId('settings-protection-section');
    expect(protection.textContent).toContain('Closed at rest (444/555)');
    expect(protection.textContent).toContain('POST /api/settings/user');
    expect(protection.textContent).toContain('server_info.openUserSettings');
    expect(view.getByTestId('installation-close-command').textContent).toContain('chmod 444');
    expect(view.getByTestId('installation-edit-command').textContent).toContain('chmod u+w');

    fireEvent.click(view.getByRole('button', { name: 'Copy Close protection command' }));
    await waitFor(() =>
      expect(view.getByRole('button', { name: 'Copy Close protection command' }).textContent).toBe(
        'Copied',
      ),
    );
    expect(writeText).toHaveBeenCalledWith(expect.stringContaining('chmod 444'));
    fireEvent.click(view.getByRole('button', { name: 'Copy Manual edit unlock command' }));
    await waitFor(() =>
      expect(
        view.getByRole('button', { name: 'Copy Manual edit unlock command' }).textContent,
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
    expect((view.getByTestId('curator-add-profile-toggle') as HTMLButtonElement).disabled).toBe(true);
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
      (view.getByRole('button', { name: 'Copy Close protection command' }) as HTMLButtonElement)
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
    fireEvent.click(view.getByTestId('curator-back-to-profiles'));
    fireEvent.click(view.getByTestId('curator-profile-select-claude-seat'));
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(view.getByTestId('curator-back-to-profiles'));
    fireEvent.click(view.getByTestId('curator-profile-select-local-qwen'));
    expect((view.getByLabelText('Profile extraBody JSON') as HTMLTextAreaElement).value).toBe('[1, 2]');
    fireEvent.click(view.getByRole('button', { name: 'Discard' }));
    expect(view.queryByTestId('curator-extrabody-error')).toBeNull();
    fireEvent.click(view.getByTestId('curator-profile-advanced-toggle'));
    expect((view.getByLabelText('Profile extraBody JSON') as HTMLTextAreaElement).value).toBe('');

    // 3. Adding an unsaved profile, opening Delete, and clicking Discard returns to menu cleanly.
    fireEvent.click(view.getByTestId('curator-back-to-profiles'));
    fireEvent.click(view.getByTestId('curator-add-profile-toggle'));
    fireEvent.change(view.getByLabelText('New curator profile ID'), {
      target: { value: 'zzz-temp' },
    });
    fireEvent.click(view.getByRole('button', { name: 'Add profile' }));
    fireEvent.click(view.getByRole('button', { name: 'Delete' }));
    expect(view.getByTestId('curator-delete-panel').textContent).toContain('zzz-temp');
    fireEvent.click(view.getByRole('button', { name: 'Discard' }));
    expect(view.queryByTestId('curator-delete-panel')).toBeNull();
    expect(view.queryByTestId('curator-profile-editor')).toBeNull();
  });

  it('consumes Fix-error Curator profile jumps once so the drawer stays closed across subsequent edits and tab switches', async () => {
    stubBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-nav-curator-pipeline')).toBeTruthy());

    // Trigger an invalid apiKeyEnv on local-qwen, dismiss the drawer, and navigate away.
    fireEvent.click(view.getByTestId('settings-nav-curator-pipeline'));
    fireEvent.click(view.getByTestId('curator-profile-select-local-qwen'));
    fireEvent.change(view.getByLabelText('Profile apiKeyEnv'), {
      target: { value: 'sk-inline-secret' },
    });
    expect(view.getByTestId('curator-apikeyenv-error')).toBeTruthy();
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(view.queryByTestId('curator-profile-editor')).toBeNull();
    fireEvent.click(view.getByTestId('settings-nav-roles'));
    expect(view.getByTestId('settings-fleet-table')).toBeTruthy();

    // Fix error jumps to Curator Pipeline and opens local-qwen once.
    fireEvent.click(view.getByTestId('settings-jump-to-error'));
    expect(view.getByTestId('curator-profile-editor')).toBeTruthy();
    expect(view.getByTestId('curator-inspector-title').textContent).toBe('local-qwen');

    // Dismissing with Escape restores focus and stays closed even when draft mutations clone profiles.
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(view.queryByTestId('curator-profile-editor')).toBeNull();
    await waitFor(() =>
      expect(document.activeElement).toBe(view.getByTestId('curator-profile-select-local-qwen')),
    );
    fireEvent.change(view.getByLabelText('Default curator pipeline profile'), {
      target: { value: 'claude-seat' },
    });
    expect(view.queryByTestId('curator-profile-editor')).toBeNull();

    // Switching away and returning to Curator Pipeline keeps the resting roster closed without a click.
    fireEvent.click(view.getByTestId('settings-nav-roles'));
    expect(view.getByTestId('settings-fleet-table')).toBeTruthy();
    fireEvent.click(view.getByTestId('settings-nav-curator-pipeline'));
    expect(view.getByTestId('settings-curator-pipeline-section')).toBeTruthy();
    expect(view.queryByTestId('curator-profile-editor')).toBeNull();

    // Clicking Fix error again still reopens the broken profile drawer on demand.
    fireEvent.click(view.getByTestId('settings-jump-to-error'));
    expect(view.getByTestId('curator-profile-editor')).toBeTruthy();
    expect(view.getByTestId('curator-inspector-title').textContent).toBe('local-qwen');
  });

  it('keeps Curator Advanced open on recovery, reopens + focuses on Fix error, and exposes low-budget warning when closed', async () => {
    stubBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-nav-curator-pipeline')).toBeTruthy());

    fireEvent.click(view.getByTestId('settings-nav-curator-pipeline'));
    fireEvent.click(view.getByTestId('curator-profile-select-local-qwen'));
    fireEvent.click(view.getByTestId('curator-profile-advanced-toggle'));
    fireEvent.change(view.getByLabelText('Profile extraBody JSON'), { target: { value: '{bad' } });
    expect(view.getByTestId('curator-extrabody-error')).toBeTruthy();

    // Manually collapsing Advanced and clicking Fix error reopens Advanced and focuses the textarea on the same profile.
    fireEvent.click(view.getByTestId('curator-profile-advanced-toggle'));
    expect(view.queryByLabelText('Profile extraBody JSON')).toBeNull();
    fireEvent.click(view.getByTestId('settings-jump-to-error'));
    const extraBodyInput = await waitFor(() => view.getByLabelText('Profile extraBody JSON'));
    await waitFor(() => expect(document.activeElement).toBe(extraBodyInput));

    // Completing valid JSON must not collapse Advanced mid-keystroke.
    fireEvent.change(extraBodyInput, { target: { value: '{"temperature": 0.2}' } });
    expect(view.queryByTestId('curator-extrabody-error')).toBeNull();
    expect(view.getByLabelText('Profile extraBody JSON')).toBeTruthy();

    // Lowering maxContext below the prompt budget minimum leaves a discoverable badge on the roster row once closed.
    fireEvent.change(view.getByLabelText('Profile maxContext'), { target: { value: '20000' } });
    expect(view.getByTestId('curator-prompt-budget-error')).toBeTruthy();
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(view.queryByTestId('curator-profile-editor')).toBeNull();
    expect(view.getByTestId('curator-profile-budget-warning-local-qwen').textContent).toBe(
      'low budget',
    );
  });

  it('swaps Curator detail in place without inert overlays, returns via Back/Escape/active-tab, gates Escape on active, and dismisses diff on local edits', async () => {
    const fetchMock = vi.fn(async (input: string) => {
      const url = String(input);
      if (url.startsWith('/api/settings/state')) return Response.json(secondaryState());
      if (url === '/api/settings/catalog') {
        return Response.json({
          ok: true,
          hostOnline: true,
          agents: SAMPLE_AGENTS,
          curatorPipelineAgent: null,
          roleProfiles: [],
          roleProfilesReadAt: null,
          catalogOrigin: 'paseo:live',
          catalogDiscovery: { source: 'fresh', readAt: '2026-12-31T16:00:00Z' },
          modelOptions: null,
          error: null,
        });
      }
      if (url === '/api/settings/user/validate') {
        return Response.json({
          ok: true,
          valid: true,
          hostOnline: true,
          changedPaths: ['orchestration.loops.defaults.maxRounds'],
          diffText: '@@ -1 +1 @@\n+maxRounds: 6',
          fieldErrors: [],
          catalogErrors: [],
          catalogWarnings: [],
          dependentClears: [],
          deferredExtraArgsConflicts: [],
        });
      }
      return Response.json({ ok: false }, { status: 404 });
    });
    vi.stubGlobal('fetch', fetchMock);

    const media = { matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() };
    window.matchMedia = ((query: string) =>
      query === '(max-width: 40rem)' ? media : originalMedia(query)) as typeof window.matchMedia;

    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-nav-curator-pipeline')).toBeTruthy());

    // Opening Curator detail at <= 40rem swaps menu out in place inside tabpanel with zero inert overlay.
    fireEvent.click(view.getByTestId('settings-nav-curator-pipeline'));
    const tabPanel = view.getByRole('tabpanel');
    fireEvent.click(view.getByTestId('curator-profile-select-local-qwen'));
    const detail = view.getByTestId('curator-profile-editor');
    expect(view.queryByTestId('settings-curator-pipeline-section')).toBeNull();
    expect(tabPanel.hasAttribute('inert')).toBe(false);
    expect(tabPanel.contains(detail)).toBe(true);
    expect(detail.contains(document.activeElement)).toBe(true);
    expect(view.getByTestId('curator-back-to-profiles').textContent).toBe(
      '← Back to Curator Profiles',
    );

    // Inactive keep-alive panel ignores Escape on Curator detail too.
    view.rerender(<SettingsPanel active={false} />);
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(view.getByTestId('curator-profile-editor')).toBeTruthy();

    view.rerender(<SettingsPanel active={true} />);
    fireEvent.click(view.getByTestId('curator-back-to-profiles'));
    expect(view.queryByTestId('curator-profile-editor')).toBeNull();
    expect(view.getByTestId('settings-curator-pipeline-section')).toBeTruthy();
    await waitFor(() =>
      expect(document.activeElement).toBe(view.getByTestId('curator-profile-select-local-qwen')),
    );

    // Returning via Escape and via clicking the active Curator Pipeline tab both restore row focus.
    fireEvent.click(view.getByTestId('curator-profile-select-claude-seat'));
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(view.queryByTestId('curator-profile-editor')).toBeNull();
    await waitFor(() =>
      expect(document.activeElement).toBe(view.getByTestId('curator-profile-select-claude-seat')),
    );
    fireEvent.click(view.getByTestId('curator-profile-select-claude-seat'));
    fireEvent.click(view.getByTestId('settings-nav-curator-pipeline'));
    expect(view.queryByTestId('curator-profile-editor')).toBeNull();
    await waitFor(() =>
      expect(document.activeElement).toBe(view.getByTestId('curator-profile-select-claude-seat')),
    );

    // Local invalid workflow edit immediately dismisses an open JSON diff preview.
    fireEvent.click(view.getByTestId('settings-nav-workflow'));
    fireEvent.click(view.getByRole('button', { name: 'Review JSON diff' }));
    await waitFor(() => expect(view.getByTestId('settings-diff-panel')).toBeTruthy());
    fireEvent.change(view.getByLabelText('Max review rounds'), { target: { value: '0' } });
    expect(view.queryByTestId('settings-diff-panel')).toBeNull();
    fireEvent.click(view.getByTestId('settings-jump-to-error'));
    await waitFor(() =>
      expect(document.activeElement).toBe(view.getByLabelText('Max review rounds')),
    );
  });

  it('ignores a delayed validation response that resolves after a local invalid workflow edit', async () => {
    const pending: { resolve: ((response: Response) => void) | null } = { resolve: null };
    const fetchMock = vi.fn((input: string) => {
      const url = String(input);
      if (url.startsWith('/api/settings/state')) return Promise.resolve(Response.json(secondaryState()));
      if (url === '/api/settings/catalog') {
        return Promise.resolve(
          Response.json({
            ok: true,
            hostOnline: true,
            agents: SAMPLE_AGENTS,
            curatorPipelineAgent: null,
            roleProfiles: [],
            roleProfilesReadAt: null,
            catalogOrigin: 'paseo:live',
            catalogDiscovery: { source: 'fresh', readAt: '2026-12-31T16:00:00Z' },
            modelOptions: null,
            error: null,
          }),
        );
      }
      if (url === '/api/settings/user/validate') {
        return new Promise<Response>((resolve) => {
          pending.resolve = resolve;
        });
      }
      return Promise.resolve(Response.json({ ok: false }, { status: 404 }));
    });
    vi.stubGlobal('fetch', fetchMock);

    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-nav-workflow')).toBeTruthy());
    fireEvent.click(view.getByTestId('settings-nav-workflow'));

    fireEvent.change(view.getByLabelText('Max review rounds'), { target: { value: '6' } });
    fireEvent.click(view.getByRole('button', { name: 'Review JSON diff' }));
    await waitFor(() => expect(pending.resolve).not.toBeNull());

    // Enter invalid local value while validation for 6 is still in flight.
    fireEvent.change(view.getByLabelText('Max review rounds'), { target: { value: '0' } });
    expect(view.getByTestId('settings-jump-to-error')).toBeTruthy();

    // Delayed validation response for 6 resolves — stale diff must NOT reopen beside invalid 0.
    pending.resolve?.(
      Response.json({
        ok: true,
        valid: true,
        hostOnline: true,
        changedPaths: ['orchestration.loops.defaults.maxRounds'],
        diffText: '@@ -1 +1 @@\n+maxRounds: 6',
        fieldErrors: [],
        catalogErrors: [],
        catalogWarnings: [],
        dependentClears: [],
        deferredExtraArgsConflicts: [],
      }),
    );
    await new Promise((r) => window.setTimeout(r, 20));
    expect(view.queryByTestId('settings-diff-panel')).toBeNull();
    expect(view.getByTestId('workflow-error-maxRounds')).toBeTruthy();
  });

  it('captures Curator menu scrollTop before swap, scrolls lower profile rows into view, and preserves Add profile draft across swap', async () => {
    stubBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-nav-curator-pipeline')).toBeTruthy());
    fireEvent.click(view.getByTestId('settings-nav-curator-pipeline'));
    const tabPanel = view.getByRole('tabpanel');

    // Open Add profile and enter unsubmitted ID + host_seat kind.
    fireEvent.click(view.getByTestId('curator-add-profile-toggle'));
    fireEvent.change(view.getByLabelText('New curator profile ID'), {
      target: { value: 'draft-curator-box' },
    });
    fireEvent.change(view.getByLabelText('New curator profile kind'), {
      target: { value: 'host_seat' },
    });

    const origRect = tabPanel.getBoundingClientRect.bind(tabPanel);
    vi.spyOn(tabPanel, 'getBoundingClientRect').mockImplementation(
      () => ({ ...origRect(), top: 0, bottom: 260, height: 260 }) as DOMRect,
    );
    const scrollSpy = vi.fn();
    const origScrollIntoView = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = scrollSpy;
    const origBtnRect = HTMLButtonElement.prototype.getBoundingClientRect;
    const rectSpy = vi
      .spyOn(HTMLButtonElement.prototype, 'getBoundingClientRect')
      .mockImplementation(function mockRect(this: HTMLButtonElement) {
        if (this.dataset.testid === 'curator-profile-select-local-qwen') {
          return { ...origBtnRect.call(this), top: 410, bottom: 452, height: 42 } as DOMRect;
        }
        return origBtnRect.call(this);
      });

    try {
      for (const triggerReturn of [
        () => fireEvent.click(view.getByTestId('curator-back-to-profiles')),
        () => fireEvent.keyDown(window, { key: 'Escape' }),
        () => fireEvent.click(view.getByTestId('settings-nav-curator-pipeline')),
      ]) {
        scrollSpy.mockClear();
        tabPanel.scrollTop = 290;
        fireEvent.click(view.getByTestId('curator-profile-select-local-qwen'));
        expect(tabPanel.scrollTop).toBe(0);
        triggerReturn();
        expect(tabPanel.scrollTop).toBe(290);
        await waitFor(() =>
          expect(document.activeElement).toBe(view.getByTestId('curator-profile-select-local-qwen')),
        );
        expect(scrollSpy).toHaveBeenCalledWith({ block: 'nearest' });
        expect((view.getByLabelText('New curator profile ID') as HTMLInputElement).value).toBe(
          'draft-curator-box',
        );
        expect((view.getByLabelText('New curator profile kind') as HTMLSelectElement).value).toBe(
          'host_seat',
        );
      }
    } finally {
      rectSpy.mockRestore();
      Element.prototype.scrollIntoView = origScrollIntoView;
    }

    // Cancel clears pending Add profile inputs cleanly.
    fireEvent.click(within(view.getByTestId('curator-add-profile-form')).getByRole('button', { name: 'Cancel' }));
    expect(view.queryByTestId('curator-add-profile-form')).toBeNull();
    fireEvent.click(view.getByTestId('curator-add-profile-toggle'));
    expect((view.getByLabelText('New curator profile ID') as HTMLInputElement).value).toBe('');
    expect((view.getByLabelText('New curator profile kind') as HTMLSelectElement).value).toBe(
      'openai_compatible',
    );

    // Submitting creates the profile and clears Add profile draft on return.
    fireEvent.change(view.getByLabelText('New curator profile ID'), {
      target: { value: 'fresh-seat' },
    });
    fireEvent.change(view.getByLabelText('New curator profile kind'), {
      target: { value: 'host_seat' },
    });
    fireEvent.click(within(view.getByTestId('curator-add-profile-form')).getByRole('button', { name: 'Add profile' }));
    expect(view.getByTestId('curator-inspector-title').textContent).toBe('fresh-seat');
    fireEvent.click(view.getByTestId('curator-back-to-profiles'));
    expect(view.queryByTestId('curator-add-profile-form')).toBeNull();

    // Reload resets pending Add profile inputs cleanly.
    fireEvent.click(view.getByTestId('curator-add-profile-toggle'));
    fireEvent.change(view.getByLabelText('New curator profile ID'), {
      target: { value: 'unsaved-before-reload' },
    });
    fireEvent.click(view.getByRole('button', { name: 'Reload' }));
    await waitFor(() => expect(view.queryByTestId('curator-add-profile-form')).toBeNull());
  });
});
