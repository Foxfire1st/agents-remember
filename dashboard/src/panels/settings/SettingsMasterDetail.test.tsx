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
      closeCommand:
        'chmod 444 ~/.config/agents-remember/settings.json && chmod 555 ~/.config/agents-remember',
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
        manager: {
          harness: 'antigravity-acp',
          model: 'gemini-4-neon-high',
          effort: 'high',
          mode: 'auto',
          notes: 'Manager role note.',
          stepUp: {
            harness: 'antigravity-acp',
            model: 'gemini-4-neon-high',
            effort: 'high',
            mode: 'auto',
            notes: 'Step-up fallback note.',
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

describe('Settings centered single-column & progressive-disclosure console', () => {
  it('renders centered single-column resting state with top tablist, hoisted Catalog, slim footer, and 0 axe violations', async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const { fetchMock } = stubRichBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-fleet-table')).toBeTruthy());

    // Zero left rail, zero SidebarToggle, zero permanently open inspector on initial load.
    expect(view.queryByTestId('settings-section-rail')).toBeNull();
    expect(view.queryByTestId('sidebar-toggle-settings-left')).toBeNull();
    expect(view.queryByTestId('settings-role-editor')).toBeNull();
    expect(view.queryByTestId('settings-inspector-backdrop')).toBeNull();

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

    // Desktop resting state passes axe-core with zero violations.
    expect((await axe.run(view.container)).violations).toEqual([]);
  });

  it('swaps Role detail page in place on click, returns via Back/Escape/active-tab with focus return, collapses step-up details, and omits eyebrow kickers', async () => {
    stubRichBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-fleet-table')).toBeTruthy());

    // Resting state shows menu only (no detail open); check quiet provenance, amber caution, and keyboard row traversal.
    expect(view.queryByTestId('settings-role-editor')).toBeNull();
    expect(view.queryByTestId('fleet-provenance-worker')).toBeNull();
    expect(view.getByTestId('fleet-provenance-architect').textContent).toBe('repo');
    expect(
      view.getByTestId('settings-fleet-table').querySelectorAll('[data-caution="true"]').length,
    ).toBeGreaterThanOrEqual(2);

    const workerRowInitial = view.getByTestId('fleet-role-row-worker');
    workerRowInitial.focus();
    fireEvent.keyDown(workerRowInitial, { key: 'ArrowDown' });
    expect(document.activeElement).toBe(view.getByTestId('fleet-role-row-reviewer'));
    expect(view.queryByTestId('settings-role-editor')).toBeNull();
    fireEvent.keyDown(view.getByTestId('fleet-role-row-reviewer'), { key: 'Home' });
    expect(document.activeElement).toBe(workerRowInitial);

    // Clicking Manager swaps menu out in place for the Manager detail page (no backdrop, no simultaneous menu).
    fireEvent.click(view.getByTestId('fleet-role-row-manager'));
    expect(view.queryByTestId('settings-fleet-table')).toBeNull();
    expect(view.queryByTestId('settings-inspector-backdrop')).toBeNull();
    expect(view.getByTestId('settings-back-to-roles').textContent).toBe('← Back to Agent Roles');
    expect(view.getByTestId('settings-inspector-title').textContent).toBe('Manager');
    expect(view.getByTestId('settings-role-editor').textContent).not.toContain('ROLE INSPECTOR');
    expect(view.getByTestId('settings-role-editor').textContent).not.toContain('Role Inspector');
    expect(view.queryByTestId('settings-stepup-more-fields')).toBeNull();
    expect(view.queryByTestId('settings-level-override')).toBeNull();
    expect((await axe.run(view.container)).violations).toEqual([]);

    // Clicking "← Back to Agent Roles" returns to menu and restores focus to Manager row.
    fireEvent.click(view.getByTestId('settings-back-to-roles'));
    expect(view.queryByTestId('settings-role-editor')).toBeNull();
    expect(view.getByTestId('settings-fleet-table')).toBeTruthy();
    await waitFor(() =>
      expect(document.activeElement).toBe(view.getByTestId('fleet-role-row-manager')),
    );

    // Pressing Escape returns to menu and restores focus.
    fireEvent.click(view.getByTestId('fleet-role-row-manager'));
    expect(view.getByTestId('settings-role-editor')).toBeTruthy();
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(view.queryByTestId('settings-role-editor')).toBeNull();
    await waitFor(() =>
      expect(document.activeElement).toBe(view.getByTestId('fleet-role-row-manager')),
    );

    // Clicking the active "Agent Roles" tab returns to menu and restores focus.
    fireEvent.click(view.getByTestId('fleet-role-row-manager'));
    fireEvent.click(view.getByTestId('settings-nav-roles'));
    expect(view.queryByTestId('settings-role-editor')).toBeNull();
    await waitFor(() =>
      expect(document.activeElement).toBe(view.getByTestId('fleet-role-row-manager')),
    );

    // Review Presenter detail shows explainer subtitle.
    fireEvent.click(view.getByTestId('fleet-role-row-review-presenter'));
    expect(view.getByTestId('settings-inspector-title').textContent).toBe('Review Presenter');
    expect(view.getByTestId('settings-role-editor').textContent).toContain('· explainer');
    fireEvent.click(view.getByTestId('settings-back-to-roles'));

    // Open Worker: Auto Accept starts On in amber caution state; Clear override restores Default.
    fireEvent.click(view.getByTestId('fleet-role-row-worker'));
    expect(view.getByTestId('settings-inspector-title').textContent).toBe('Worker');
    expect(view.getByTestId('settings-role-editor').textContent).not.toContain('Worker (worker)');
    const autoAccept = view.getByRole('radiogroup', { name: 'Auto Accept' });
    const onBtn = within(autoAccept).getByRole('radio', { name: 'On' });
    expect(onBtn.getAttribute('aria-checked')).toBe('true');
    expect(onBtn.getAttribute('data-caution')).toBe('true');
    fireEvent.click(view.getByRole('button', { name: 'Clear override for Auto Accept' }));
    expect(within(autoAccept).getByRole('radio', { name: 'Default' }).getAttribute('aria-checked')).toBe(
      'true',
    );

    // Revert Worker edits undoes only Worker while keeping edits on Architect.
    fireEvent.click(view.getByTestId('settings-back-to-roles'));
    fireEvent.click(view.getByTestId('fleet-role-row-architect'));
    fireEvent.change(view.getByLabelText('Architect mode'), { target: { value: 'default' } });
    fireEvent.click(view.getByTestId('settings-back-to-roles'));
    fireEvent.click(view.getByTestId('fleet-role-row-worker'));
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

    // Open Worker drawer.
    fireEvent.click(view.getByTestId('fleet-role-row-worker'));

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

    // Navigate away to Workflow & Gates, then click Fix error to jump straight back to Worker drawer.
    fireEvent.click(view.getByTestId('settings-nav-workflow'));
    expect(view.getByTestId('settings-workflow-section')).toBeTruthy();
    fireEvent.click(view.getByTestId('settings-jump-to-error'));
    expect(view.getByTestId('settings-role-editor')).toBeTruthy();
    expect(view.getByTestId('settings-inspector-title').textContent).toBe('Worker');

    // Switch back to Append -> dirty count clears cleanly when body restored.
    fireEvent.change(view.getByLabelText('Worker instructions'), {
      target: { value: 'Global Worker default.' },
    });
    const currentModeGroup = view.getByTestId('settings-instructions-mode');
    fireEvent.click(within(currentModeGroup).getByRole('radio', { name: 'Append' }));
    expect(view.queryByTestId('settings-dirty-count')).toBeNull();

    // Open non-modal JSON diff while drawer is open: first Escape closes diff (keeping drawer open) and restores focus to trigger; second Escape closes drawer.
    const diffBtn = view.getByRole('button', { name: 'Review JSON diff' });
    fireEvent.click(diffBtn);
    await waitFor(() => expect(view.getByTestId('settings-diff-panel')).toBeTruthy());
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(view.queryByTestId('settings-diff-panel')).toBeNull();
    expect(view.getByTestId('settings-role-editor')).toBeTruthy();
    await waitFor(() => expect(document.activeElement).toBe(diffBtn));
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(view.queryByTestId('settings-role-editor')).toBeNull();
    view.unmount();

    // Narrow <= 40rem drawer keeps roster scroll position intact, restores focus on Back to roles,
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
    fireEvent.click(narrowView.getByTestId('settings-back-to-roles'));
    expect(narrowView.queryByTestId('settings-role-editor')).toBeNull();
    expect(tabPanel.scrollTop).toBe(220);
    await waitFor(() =>
      expect(document.activeElement).toBe(narrowView.getByTestId('fleet-role-row-architect')),
    );
    tabPanel.scrollTop = 215;
    fireEvent.click(narrowView.getByTestId('settings-nav-curator-pipeline'));
    expect(narrowView.getByTestId('settings-curator-pipeline-section')).toBeTruthy();
    expect(tabPanel.scrollTop).toBe(0);
  });

  it('keeps step-up and level-override disclosures open mid-keystroke and reopens + focuses collapsed errors on Fix error', async () => {
    stubRichBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-fleet-table')).toBeTruthy());

    // Step-up <overwrite> note stays expanded when user types the first valid character.
    fireEvent.click(view.getByTestId('fleet-role-row-worker'));
    fireEvent.click(view.getByTestId('settings-stepup-more-toggle'));
    const stepUpMode = within(view.getByTestId('settings-stepup-more-fields')).getByTestId(
      'settings-instructions-mode',
    );
    fireEvent.click(within(stepUpMode).getByRole('radio', { name: 'Overwrite' }));
    expect(view.getByTestId('settings-jump-to-error')).toBeTruthy();

    // Manually collapsing More step-up options while invalid, then clicking Fix error reopens and focuses the textarea.
    fireEvent.click(view.getByTestId('settings-stepup-more-toggle'));
    expect(view.queryByTestId('settings-stepup-more-fields')).toBeNull();
    fireEvent.click(view.getByTestId('settings-jump-to-error'));
    await waitFor(() => expect(view.getByTestId('settings-stepup-more-fields')).toBeTruthy());
    const stepUpNotes = view.getByLabelText('Worker step-up instructions');
    await waitFor(() => expect(document.activeElement).toBe(stepUpNotes));

    // Typing valid text clears the error without slamming the disclosure shut.
    fireEvent.change(stepUpNotes, { target: { value: 'Escalate cleanly.' } });
    expect(view.getByTestId('settings-stepup-more-fields')).toBeTruthy();
    expect(view.queryByTestId('settings-jump-to-error')).toBeNull();

    // Level-override <overwrite> inside Advanced behaves identically.
    fireEvent.click(view.getByTestId('settings-advanced-toggle'));
    const levelMode = within(view.getByTestId('settings-level-override')).getByTestId(
      'settings-instructions-mode',
    );
    fireEvent.click(within(levelMode).getByRole('radio', { name: 'Overwrite' }));
    fireEvent.click(view.getByTestId('settings-advanced-toggle'));
    expect(view.queryByTestId('settings-level-override')).toBeNull();
    fireEvent.click(view.getByTestId('settings-jump-to-error'));
    await waitFor(() => expect(view.getByTestId('settings-level-override')).toBeTruthy());
    const levelNotes = view.getByLabelText('Worker leaf override instructions');
    await waitFor(() => expect(document.activeElement).toBe(levelNotes));
    fireEvent.change(levelNotes, { target: { value: 'Leaf baseline replacement.' } });
    expect(view.getByTestId('settings-level-override')).toBeTruthy();
  });

  it('ignores Escape while inactive (keep-alive) and moves focus into swapped Role detail without inert overlays', async () => {
    stubRichBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-fleet-table')).toBeTruthy());

    fireEvent.click(view.getByTestId('fleet-role-row-manager'));
    const detail = view.getByTestId('settings-role-editor');
    expect(detail.getAttribute('data-entered')).toBe('true');
    expect(detail.getAttribute('data-detail-surface')).toBe('settings-role-editor');
    expect(view.queryByTestId('settings-fleet-table')).toBeNull();
    expect(detail.contains(document.activeElement)).toBe(true);
    expect(view.getByRole('tabpanel').hasAttribute('inert')).toBe(false);

    const diffBtn = view.getByRole('button', { name: 'Review JSON diff' });
    fireEvent.click(diffBtn);
    await waitFor(() => expect(view.getByTestId('settings-diff-panel')).toBeTruthy());

    // While hidden under keep-alive, Escape must not dismiss diff or swapped detail view.
    view.rerender(<SettingsPanel active={false} />);
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(view.getByTestId('settings-diff-panel')).toBeTruthy();
    expect(view.getByTestId('settings-role-editor')).toBeTruthy();

    // Reactivating restores layered Escape handling (diff first, then detail -> menu).
    view.rerender(<SettingsPanel active={true} />);
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(view.queryByTestId('settings-diff-panel')).toBeNull();
    expect(view.getByTestId('settings-role-editor')).toBeTruthy();
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(view.queryByTestId('settings-role-editor')).toBeNull();
    await waitFor(() =>
      expect(document.activeElement).toBe(view.getByTestId('fleet-role-row-manager')),
    );
    view.unmount();

    // Narrow viewport swaps in place inside the same tabpanel (no inert overlay) and restores row focus.
    const media = { matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() };
    window.matchMedia = ((query: string) =>
      query === '(max-width: 40rem)' ? media : originalMedia(query)) as typeof window.matchMedia;
    const narrowView = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(narrowView.getByTestId('settings-fleet-table')).toBeTruthy());
    const tabPanel = narrowView.getByRole('tabpanel');
    fireEvent.click(narrowView.getByTestId('fleet-role-row-worker'));
    const narrowDetail = narrowView.getByTestId('settings-role-editor');
    expect(narrowView.queryByTestId('settings-fleet-table')).toBeNull();
    expect(tabPanel.hasAttribute('inert')).toBe(false);
    expect(tabPanel.contains(narrowDetail)).toBe(true);
    expect(narrowDetail.contains(document.activeElement)).toBe(true);
    fireEvent.click(narrowView.getByTestId('settings-back-to-roles'));
    expect(narrowView.getByTestId('settings-fleet-table')).toBeTruthy();
    await waitFor(() =>
      expect(document.activeElement).toBe(narrowView.getByTestId('fleet-role-row-worker')),
    );
  });

  it('captures menu scrollTop before swap and scrolls lower role rows into view across Back, Escape, and active-tab returns', async () => {
    stubRichBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-fleet-table')).toBeTruthy());
    const tabPanel = view.getByRole('tabpanel');

    // Simulate a tall scrolled menu where unmounting clamps scrollTop if read post-render.
    tabPanel.scrollTop = 360;
    const origRect = tabPanel.getBoundingClientRect.bind(tabPanel);
    vi.spyOn(tabPanel, 'getBoundingClientRect').mockImplementation(
      () => ({ ...origRect(), top: 0, bottom: 320, height: 320 }) as DOMRect,
    );

    const scrollSpy = vi.fn();
    const origScrollIntoView = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = scrollSpy;
    const origBtnRect = HTMLButtonElement.prototype.getBoundingClientRect;
    const rectSpy = vi
      .spyOn(HTMLButtonElement.prototype, 'getBoundingClientRect')
      .mockImplementation(function mockRect(this: HTMLButtonElement) {
        if (this.dataset.testid === 'fleet-role-row-consolidation-reviewer') {
          return { ...origBtnRect.call(this), top: 440, bottom: 484, height: 44 } as DOMRect;
        }
        return origBtnRect.call(this);
      });

    try {
      for (const triggerReturn of [
        () => fireEvent.click(view.getByTestId('settings-back-to-roles')),
        () => fireEvent.keyDown(window, { key: 'Escape' }),
        () => fireEvent.click(view.getByTestId('settings-nav-roles')),
      ]) {
        scrollSpy.mockClear();
        tabPanel.scrollTop = 360;
        fireEvent.click(view.getByTestId('fleet-role-row-consolidation-reviewer'));
        expect(tabPanel.scrollTop).toBe(0);
        triggerReturn();
        expect(tabPanel.scrollTop).toBe(360);
        await waitFor(() =>
          expect(document.activeElement).toBe(
            view.getByTestId('fleet-role-row-consolidation-reviewer'),
          ),
        );
        expect(scrollSpy).toHaveBeenCalledWith({ block: 'nearest' });
      }
    } finally {
      rectSpy.mockRestore();
      Element.prototype.scrollIntoView = origScrollIntoView;
    }
  });

  it('preserves pending Global Defaults custom-harness draft across role detail swap and resets on Done, submit, and Reload', async () => {
    stubRichBackend();
    const view = render(<SettingsPanel active={true} />);
    await waitFor(() => expect(view.getByTestId('settings-fleet-table')).toBeTruthy());

    // Open Global Defaults inline editor and type an unsubmitted custom harness ID.
    fireEvent.click(view.getByTestId('settings-global-defaults-toggle'));
    fireEvent.change(view.getByLabelText('New custom harness ID'), {
      target: { value: 'draft-custom-runner' },
    });

    // Swapping to role detail and returning via Back must preserve expanded state + typed text.
    fireEvent.click(view.getByTestId('fleet-role-row-manager'));
    expect(view.getByTestId('settings-role-editor')).toBeTruthy();
    fireEvent.click(view.getByTestId('settings-back-to-roles'));
    const restoredInput = view.getByLabelText('New custom harness ID') as HTMLInputElement;
    expect(restoredInput.value).toBe('draft-custom-runner');
    await waitFor(() =>
      expect(document.activeElement).toBe(view.getByTestId('fleet-role-row-manager')),
    );

    // Collapsing with Done clears the unsubmitted draft cleanly.
    fireEvent.click(view.getByTestId('settings-global-defaults-toggle'));
    fireEvent.click(view.getByTestId('settings-global-defaults-toggle'));
    expect((view.getByLabelText('New custom harness ID') as HTMLInputElement).value).toBe('');

    // Submitting adds the harness chip and clears the input cleanly.
    fireEvent.change(view.getByLabelText('New custom harness ID'), {
      target: { value: 'submitted-runner' },
    });
    fireEvent.click(view.getByRole('button', { name: 'Add harness' }));
    expect(view.getByTestId('custom-harnesses-list').textContent).toContain('submitted-runner');
    expect((view.getByLabelText('New custom harness ID') as HTMLInputElement).value).toBe('');

    // Reload resets both the open state and any pending unsubmitted text.
    fireEvent.change(view.getByLabelText('New custom harness ID'), {
      target: { value: 'before-reload' },
    });
    fireEvent.click(view.getByRole('button', { name: 'Reload' }));
    await waitFor(() => expect(view.queryByLabelText('New custom harness ID')).toBeNull());
  });
});
