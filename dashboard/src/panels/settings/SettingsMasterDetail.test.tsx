import { cleanup, fireEvent, render, waitFor, within } from '@testing-library/react';
import axe from 'axe-core';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { RoleAgentChoice } from '../../data/paseoCatalog';
import type { SettingsStateResponse } from '../../data/settingsApi';
import { dashboardStore } from '../../data/store';
import { SettingsPanel } from './SettingsPanel';

const RICH_AGENTS: RoleAgentChoice[] = [
  {
    id: 'antigravity-acp',
    label: 'Antigravity (ACP)',
    modelsKnown: true,
    modesKnown: true,
    modes: [
      { id: 'auto', label: 'Auto' },
      { id: 'session', label: 'Session' },
    ],
    defaultModeId: 'auto',
    models: [
      {
        id: 'gemini-4-neon-xhigh',
        label: 'Gemini Neon (XHigh)',
        isDefault: true,
        efforts: [
          { id: 'high', label: 'High' },
          { id: 'xhigh', label: 'Extra (xhigh)' },
        ],
        defaultEffort: 'high',
        features: [
          {
            id: 'auto_accept',
            label: 'Auto Accept',
            type: 'toggle',
            value: false,
            permissionBearing: true,
          },
        ],
        discovery: {
          efforts: { source: 'fresh', readAt: '2027-01-01T11:18:21Z' },
          features: { source: 'fresh', readAt: '2027-01-01T11:18:21Z' },
          serviceTiers: { source: 'fresh', readAt: '2027-01-01T11:18:21Z' },
        },
      },
      {
        id: 'gemini-4-neon-high',
        label: 'Gemini Neon (High)',
        efforts: [{ id: 'high', label: 'High' }],
        defaultEffort: 'high',
        discovery: {
          efforts: { source: 'fresh', readAt: '2027-01-01T11:18:21Z' },
          features: { source: 'fresh', readAt: '2027-01-01T11:18:21Z' },
          serviceTiers: { source: 'fresh', readAt: '2027-01-01T11:18:21Z' },
        },
      },
    ],
  },
  {
    id: 'claude',
    label: 'Claude',
    modelsKnown: true,
    modesKnown: true,
    modes: [
      { id: 'default', label: 'Default' },
      { id: 'bypassPermissions', label: 'Bypass' },
    ],
    defaultModeId: 'default',
    models: [
      {
        id: 'claude-opus-5-5',
        label: 'Claude Opus 5.5',
        isDefault: true,
        efforts: [{ id: 'xhigh', label: 'Extra (xhigh)' }],
      },
    ],
  },
  {
    id: 'codex',
    label: 'Codex',
    modelsKnown: true,
    modesKnown: true,
    modes: [
      { id: 'auto', label: 'Auto' },
      { id: 'full-access', label: 'Full Access' },
    ],
    defaultModeId: 'auto',
    models: [{ id: 'gpt-6.3-astra', label: 'GPT 6.3 Astra', isDefault: true }],
  },
];

function richState(): SettingsStateResponse {
  return {
    ok: true,
    userPath: '/home/firefox/.config/agents-remember/settings.json',
    fileExists: true,
    etag: 'etag-v2-1',
    hostOnline: true,
    hostStatusDetail: null,
    protection: {
      userPath: '/home/firefox/.config/agents-remember/settings.json',
      fileExists: true,
      fileOpen: false,
      folderOpen: false,
      closeCommand: 'chmod 444 ~/.config/agents-remember/settings.json && chmod 555 ~/.config/agents-remember',
      editCommand: 'chmod u+w ~/.config/agents-remember ~/.config/agents-remember/settings.json',
    },
    settings: {
      roles: {
        worker: {
          harness: 'antigravity-acp',
          model: 'gemini-4-neon-xhigh',
          effort: 'xhigh',
          mode: 'auto',
          featureValues: { auto_accept: true },
          notes: 'Global Worker default.',
          stepUp: {
            model: 'gemini-4-neon-high',
            afterTries: 3,
          },
        },
        architect: {
          harness: 'claude',
          model: 'claude-opus-5-5',
          effort: 'xhigh',
          mode: 'bypassPermissions',
        },
        'review-presenter': {
          harness: 'codex',
          model: 'gpt-6.3-astra',
          effort: 'ultra',
          mode: 'full-access',
        },
      },
      rolesPerLevel: {},
      spawn: {},
      harnesses: { hermes: {}, opencode: {} },
      curatorPipeline: { defaultProfile: 'local-strata', profiles: {} },
      loops: { defaults: { maxRounds: 5 } },
      roleMessageLimit: 1000,
      landing: { commitCheckTimeoutSeconds: 900 },
      qualityGate: { masterFullCheck: false },
    },
    preservedExtraArgs: { roles: {}, rolesPerLevel: {}, harnesses: {} },
    preservedTopLevelKeys: [],
    preservedDeferredKeys: [],
    unusedKeys: [],
    loadError: null,
    repoId: 'agents-remember',
    availableRepos: ['agents-remember'],
    provenance: {
      repoOverrides: {
        source: '/home/firefox/projects/agents-remember/system/settings.json',
        fields: { 'orchestration.roles.architect.effort': 'xhigh' },
      },
      hostProfiles: { readAt: '2027-01-01T11:18:21Z', roles: {} },
    },
    writeToken: 'tok-v2',
  };
}

function stubRichBackend() {
  const fetchMock = vi.fn(async (input: string) => {
    const url = String(input);
    if (url.startsWith('/api/settings/state')) return Response.json(richState());
    if (url === '/api/settings/catalog') {
      return Response.json({
        ok: true,
        hostOnline: true,
        agents: RICH_AGENTS,
        curatorPipelineAgent: null,
        roleProfiles: [],
        roleProfilesReadAt: '2027-01-01T11:18:21Z',
        catalogOrigin: 'paseo:live',
        catalogDiscovery: { source: 'fresh', readAt: '2027-01-01T11:18:21Z' },
        modelOptions: null,
        error: null,
      });
    }
    if (url === '/api/settings/user/validate') {
      return Response.json({
        ok: true,
        valid: true,
        hostOnline: true,
        fieldErrors: [],
        catalogErrors: [],
        catalogWarnings: [],
        dependentClears: [],
        deferredExtraArgsConflicts: [],
        diffText: '--- current\n+++ candidate\n@@ -1 +1 @@\n-old\n+new',
        changedPaths: ['orchestration.roles.worker.notes'],
      });
    }
    return Response.json({ ok: false }, { status: 404 });
  });
  vi.stubGlobal('fetch', fetchMock);
  return { fetchMock };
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

describe('Settings v2 native Master–Detail console', () => {
  it('renders single-row top tablist with roving tabIndex, ArrowLeft/ArrowRight, Read-only tag, hoisted Catalog, and slim footer', async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const { fetchMock } = stubRichBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-fleet-table')).toBeTruthy());

    // Zero left rail or SidebarToggle.
    expect(view.queryByTestId('settings-section-rail')).toBeNull();
    expect(view.queryByTestId('sidebar-toggle-settings-left')).toBeNull();

    // Horizontal tablist with roving tabIndex and spelled-out Read-only chip (never 'ro').
    const tablist = view.getByTestId('settings-section-tablist');
    expect(tablist.getAttribute('role')).toBe('tablist');
    const rolesTab = view.getByTestId('settings-nav-roles');
    const curatorTab = view.getByTestId('settings-nav-curator-pipeline');
    const installTab = view.getByTestId('settings-nav-installation');
    expect(rolesTab.getAttribute('role')).toBe('tab');
    expect(rolesTab.getAttribute('aria-selected')).toBe('true');
    expect(rolesTab.getAttribute('tabindex')).toBe('0');
    expect(curatorTab.getAttribute('tabindex')).toBe('-1');
    expect(installTab.textContent).toContain('Read-only');
    expect(installTab.textContent).not.toMatch(/\bro\b/);

    // ArrowRight / ArrowLeft traverse tabs.
    rolesTab.focus();
    fireEvent.keyDown(rolesTab, { key: 'ArrowRight' });
    expect(document.activeElement).toBe(curatorTab);
    expect(curatorTab.getAttribute('aria-selected')).toBe('true');
    fireEvent.keyDown(curatorTab, { key: 'ArrowLeft' });
    expect(document.activeElement).toBe(rolesTab);

    // Hoisted global Catalog refresh button and slim copyable footer.
    const catalogCallsBefore = fetchMock.mock.calls.filter(
      (c) => String(c[0]) === '/api/settings/catalog',
    ).length;
    fireEvent.click(view.getByRole('button', { name: 'Refresh catalog' }));
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.filter((c) => String(c[0]) === '/api/settings/catalog').length,
      ).toBeGreaterThan(catalogCallsBefore),
    );
    expect(view.getByTestId('settings-catalog-freshness').textContent).toContain('Catalog: fresh');
    fireEvent.click(view.getByTestId('settings-user-path'));
    await waitFor(() => expect(view.getByTestId('settings-user-path').textContent).toContain('Copied'));
    expect(writeText).toHaveBeenCalledWith('/home/firefox/.config/agents-remember/settings.json');

    // Desktop accessibility check.
    expect((await axe.run(view.container)).violations).toEqual([]);
  });

  it('supports Fleet Roster keyboard traversal, amber caution modes, quiet user provenance, Revert vs Clear overrides, and Step-Up More disclosure', async () => {
    stubRichBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-fleet-table')).toBeTruthy());

    // Clean Inspector title (never "Worker (worker)"), and Review Presenter · explainer subtitle.
    expect(view.getByTestId('settings-inspector-title').textContent).toBe('Worker');
    expect(view.getByTestId('settings-role-editor').textContent).not.toContain('Worker (worker)');

    // Uniform user provenance stays quiet in Fleet Roster; non-user repo override shows badge.
    expect(view.queryByTestId('fleet-provenance-worker')).toBeNull();
    expect(view.getByTestId('fleet-provenance-architect').textContent).toBe('repo');

    // Amber caution tint on bypassPermissions and full-access rows.
    const table = view.getByTestId('settings-fleet-table');
    const cautionCells = table.querySelectorAll('[data-caution="true"]');
    expect(cautionCells.length).toBeGreaterThanOrEqual(2);

    // Fleet keyboard traversal with ArrowDown / End / Home.
    const workerRow = view.getByTestId('fleet-role-row-worker');
    workerRow.focus();
    fireEvent.keyDown(workerRow, { key: 'ArrowDown' });
    expect(document.activeElement).toBe(view.getByTestId('fleet-role-row-reviewer'));
    expect(view.getByTestId('settings-inspector-title').textContent).toBe('Reviewer');
    fireEvent.keyDown(view.getByTestId('fleet-role-row-reviewer'), { key: 'Home' });
    expect(document.activeElement).toBe(workerRow);

    // Review Presenter shows explainer subtitle.
    fireEvent.click(view.getByTestId('fleet-role-row-review-presenter'));
    expect(view.getByTestId('settings-inspector-title').textContent).toBe('Review Presenter');
    expect(view.getByTestId('settings-role-editor').textContent).toContain('· explainer');
    fireEvent.click(workerRow);

    // Auto Accept starts On in amber caution state; Clear override restores Default.
    const autoAccept = view.getByRole('radiogroup', { name: 'Auto Accept' });
    const onBtn = within(autoAccept).getByRole('radio', { name: 'On' });
    expect(onBtn.getAttribute('aria-checked')).toBe('true');
    expect(onBtn.getAttribute('data-caution')).toBe('true');
    fireEvent.click(view.getByRole('button', { name: 'Clear Auto Accept' }));
    expect(within(autoAccept).getByRole('radio', { name: 'Default' }).getAttribute('aria-checked')).toBe(
      'true',
    );

    // Revert Worker edits undoes only Worker while keeping edits on Architect.
    fireEvent.click(view.getByTestId('fleet-role-row-architect'));
    fireEvent.change(view.getByLabelText('Architect mode'), { target: { value: 'default' } });
    fireEvent.click(workerRow);
    expect(view.getByTestId('settings-revert-role').textContent).toBe('Revert Worker edits');
    fireEvent.click(view.getByTestId('settings-revert-role'));
    const restoredAutoAccept = view.getByRole('radiogroup', { name: 'Auto Accept' });
    expect(within(restoredAutoAccept).getByRole('radio', { name: 'On' }).getAttribute('aria-checked')).toBe(
      'true',
    );
    expect(view.getByTestId('settings-dirty-count').textContent).toBe('1 unsaved');

    // Clear overrides wipes saved Worker overrides back to inherited defaults.
    fireEvent.click(view.getByTestId('settings-clear-role-overrides'));
    expect((view.getByLabelText('Worker harness') as HTMLSelectElement).value).toBe('');
    expect(view.getByTestId('settings-inspector-provenance').textContent).toBe('Host default');

    // Revert Worker again to test Step-Up numeric After Tries and More step-up options disclosure.
    fireEvent.click(view.getByTestId('settings-revert-role'));
    const afterTries = view.getByLabelText('Worker step-up after tries') as HTMLInputElement;
    expect(afterTries.type).toBe('number');
    expect(afterTries.value).toBe('3');
    expect(view.queryByTestId('settings-stepup-more-fields')).toBeNull();
    fireEvent.click(view.getByTestId('settings-stepup-more-toggle'));
    expect(view.getByTestId('settings-stepup-more-fields')).toBeTruthy();
  });

  it('handles byte-safe Append/Overwrite toggle, Escape diff focus return, Fix error jump, and narrow Back-to-roles focus return', async () => {
    stubRichBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-fleet-table')).toBeTruthy());

    // Clicking already-active Append leaves bytes untouched (dirty count stays absent).
    const modeGroup = view.getByTestId('settings-instructions-mode');
    fireEvent.click(within(modeGroup).getByRole('radio', { name: 'Append' }));
    expect(view.queryByTestId('settings-dirty-count')).toBeNull();

    // Switching Append -> Overwrite with existing body marks dirty; clearing body triggers empty overwrite alert + Fix error jump.
    fireEvent.click(within(modeGroup).getByRole('radio', { name: 'Overwrite' }));
    expect(view.getByTestId('settings-dirty-count').textContent).toBe('1 unsaved');
    fireEvent.change(view.getByLabelText('Worker instructions'), { target: { value: '' } });
    expect(view.getByTestId('settings-empty-overwrite-error')).toBeTruthy();
    expect((view.getByRole('button', { name: /^Save/ }) as HTMLButtonElement).disabled).toBe(true);
    expect(view.getByTestId('settings-tab-error-roles')).toBeTruthy();

    // Navigate away to Workflow & Gates, then click Fix error to jump straight back to Worker.
    fireEvent.click(view.getByTestId('settings-nav-workflow'));
    expect(view.getByTestId('settings-workflow-section')).toBeTruthy();
    fireEvent.click(view.getByTestId('settings-jump-to-error'));
    expect(view.getByTestId('settings-role-editor')).toBeTruthy();

    // Switch back to Append -> dirty count clears cleanly when body restored.
    fireEvent.change(view.getByLabelText('Worker instructions'), {
      target: { value: 'Global Worker default.' },
    });
    const currentModeGroup = view.getByTestId('settings-instructions-mode');
    fireEvent.click(within(currentModeGroup).getByRole('radio', { name: 'Append' }));
    expect(view.queryByTestId('settings-dirty-count')).toBeNull();

    // Open non-modal JSON diff and press Escape -> closes and restores focus to trigger.
    const diffBtn = view.getByRole('button', { name: 'Review JSON diff' });
    fireEvent.click(diffBtn);
    await waitFor(() => expect(view.getByTestId('settings-diff-panel')).toBeTruthy());
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(view.queryByTestId('settings-diff-panel')).toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(diffBtn));
    view.unmount();

    // Narrow <= 40rem drill-in resets tabpanel scrollTop to 0, restores scroll & focus on Back to roles,
    // and resets scrollTop to 0 when switching sections.
    const media = { matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() };
    window.matchMedia = ((query: string) =>
      query === '(max-width: 40rem)' ? media : originalMedia(query)) as typeof window.matchMedia;
    const narrowView = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(narrowView.getByTestId('settings-fleet-table')).toBeTruthy());
    const tabPanel = narrowView.getByRole('tabpanel');
    tabPanel.scrollTop = 220;
    fireEvent.click(narrowView.getByTestId('fleet-role-row-architect'));
    expect(narrowView.getByTestId('settings-inspector-title').textContent).toBe('Architect');
    expect(tabPanel.scrollTop).toBe(0);
    fireEvent.click(narrowView.getByTestId('settings-back-to-roles'));
    expect(tabPanel.scrollTop).toBe(220);
    await waitFor(() =>
      expect(document.activeElement).toBe(narrowView.getByTestId('fleet-role-row-architect')),
    );
    tabPanel.scrollTop = 215;
    fireEvent.click(narrowView.getByTestId('settings-nav-curator-pipeline'));
    expect(narrowView.getByTestId('settings-curator-pipeline-section')).toBeTruthy();
    expect(tabPanel.scrollTop).toBe(0);
  });
});
