import { memo, useCallback, useEffect, useRef, useState, type KeyboardEvent } from 'react';

import { useNarrowCockpit } from '../../cockpit/layout';
import { useSidebar } from '../../grammar/SidebarToggle';
import { SettingsActionBar, SettingsDiffPanel } from './ActionBar';
import { SettingsBanners } from './Banners';
import { CuratorPipelineSection } from './CuratorPipelineSection';
import { isValidEnvVarName, type LocalFieldDraft } from './curatorPipelineModel';
import { FleetOverviewTable, GlobalRoleDefaultsStrip } from './FleetTable';
import { InstallationSection } from './InstallationSection';
import { SETTINGS_ROLES } from './model';
import { RoleEditor } from './RoleEditor';
import { profileListBox } from './secondaryStyles';
import {
  hintText,
  mainColumn,
  railHeading,
  railNavButton,
  sectionRail,
  settingsShell,
  workspaceGrid,
} from './styles';
import { useSettingsController } from './useSettingsController';
import { WorkflowQualitySection } from './WorkflowQualitySection';

type Controller = ReturnType<typeof useSettingsController>;
type SettingsSectionId = 'roles' | 'curator-pipeline' | 'workflow' | 'installation';

const SECTION_ITEMS: ReadonlyArray<{ id: SettingsSectionId; label: string }> = [
  { id: 'roles', label: 'Agent Roles' },
  { id: 'curator-pipeline', label: 'Curator Pipeline' },
  { id: 'workflow', label: 'Workflow & Quality Gates' },
  { id: 'installation', label: 'Installation (Read-Only)' },
];

function sectionBadge(id: SettingsSectionId, profileCount: number): string {
  if (id === 'roles') return String(SETTINGS_ROLES.length);
  if (id === 'curator-pipeline') return String(profileCount);
  if (id === 'workflow') return '5';
  return 'ro';
}

function handleRailKeyDown(
  event: KeyboardEvent<HTMLElement>,
  currentIndex: number,
  buttonsRef: { current: Array<HTMLButtonElement | null> },
  onSelect: (id: SettingsSectionId) => void,
): void {
  let nextIndex = -1;
  if (event.key === 'ArrowDown') nextIndex = (currentIndex + 1) % SECTION_ITEMS.length;
  else if (event.key === 'ArrowUp') {
    nextIndex = (currentIndex - 1 + SECTION_ITEMS.length) % SECTION_ITEMS.length;
  } else if (event.key === 'Home') nextIndex = 0;
  else if (event.key === 'End') nextIndex = SECTION_ITEMS.length - 1;
  if (nextIndex < 0) return;
  event.preventDefault();
  onSelect(SECTION_ITEMS[nextIndex].id);
  buttonsRef.current[nextIndex]?.focus();
}

function SettingsSectionRail({
  open,
  narrow,
  activeSection,
  selectedRole,
  profileCount,
  onSelectSection,
  onSelectRole,
}: {
  open: boolean;
  narrow: boolean;
  activeSection: SettingsSectionId;
  selectedRole: string;
  profileCount: number;
  onSelectSection: (section: SettingsSectionId) => void;
  onSelectRole: (roleId: string) => void;
}) {
  const navButtonsRef = useRef<Array<HTMLButtonElement | null>>([]);
  return (
    <aside
      id="settings-section-rail"
      aria-label="Settings sections"
      className={sectionRail}
      style={!open ? { display: 'none' } : undefined}
      aria-hidden={!open || undefined}
      inert={!open || undefined}
      data-testid="settings-section-rail"
      data-narrow={narrow ? 'true' : 'false'}
    >
      <nav aria-label="Settings section navigation" className={profileListBox}>
        <h2 className={railHeading}>Sections</h2>
        {SECTION_ITEMS.map((item, idx) => (
          <button
            key={item.id}
            ref={(el) => {
              navButtonsRef.current[idx] = el;
            }}
            type="button"
            className={railNavButton({ active: activeSection === item.id })}
            aria-current={activeSection === item.id ? 'page' : undefined}
            data-testid={`settings-nav-${item.id}`}
            onClick={() => onSelectSection(item.id)}
            onKeyDown={(event) => handleRailKeyDown(event, idx, navButtonsRef, onSelectSection)}
          >
            <span>{item.label}</span>
            <span>{sectionBadge(item.id, profileCount)}</span>
          </button>
        ))}
      </nav>
      {activeSection === 'roles' ? (
        <>
          <h3 className={railHeading}>Roles</h3>
          {SETTINGS_ROLES.map((role) => (
            <button
              key={role.id}
              type="button"
              className={railNavButton({ active: selectedRole === role.id })}
              aria-pressed={selectedRole === role.id}
              onClick={() => onSelectRole(role.id)}
            >
              <span>{role.label}</span>
            </button>
          ))}
        </>
      ) : null}
    </aside>
  );
}

function AgentRolesContent({
  active,
  controller,
  selectedRole,
  readOnly,
  onSelectRole,
}: {
  active: boolean;
  controller: Controller;
  selectedRole: string;
  readOnly: boolean;
  onSelectRole: (roleId: string) => void;
}) {
  const { draft, loadedState: state } = controller;
  if (!draft || !state) return null;
  return (
    <>
      <GlobalRoleDefaultsStrip
        draft={draft}
        agents={controller.catalog.agents}
        preservedExtraArgs={state.preservedExtraArgs}
        disabled={readOnly}
        onUpdateDraft={controller.updateDraft}
      />
      <FleetOverviewTable
        draft={draft}
        provenance={state.provenance}
        operations={controller.operations}
        selectedRole={selectedRole}
        onSelectRole={onSelectRole}
      />
      <RoleEditor
        active={active}
        hostOnline={state.hostOnline}
        roleId={selectedRole}
        draft={draft}
        catalog={controller.catalog}
        catalogGeneration={controller.catalogGeneration}
        catalogRefreshing={controller.catalogRefreshing}
        preservedExtraArgs={state.preservedExtraArgs}
        removedExtraArgs={controller.removedExtraArgs}
        provenance={state.provenance}
        availableRepos={state.availableRepos}
        selectedRepo={controller.selectedRepo}
        disabled={readOnly}
        onUpdateDraft={controller.updateDraft}
        onToggleRemoveExtraArgs={controller.toggleRemoveExtraArgs}
        onRefreshCatalog={controller.refreshCatalog}
        onSelectRepo={controller.selectRepo}
      />
    </>
  );
}

function SettingsMainContent({
  active,
  activeSection,
  controller,
  selectedRole,
  readOnly,
  localDrafts,
  onSelectRole,
}: {
  active: boolean;
  activeSection: SettingsSectionId;
  controller: Controller;
  selectedRole: string;
  readOnly: boolean;
  localDrafts: LocalValidationDrafts;
  onSelectRole: (roleId: string) => void;
}) {
  const { draft, loadedState: state } = controller;
  if (controller.loading && !draft) {
    return (
      <p className={hintText} role="status">
        Loading settings…
      </p>
    );
  }
  if (!draft || !state) return null;
  if (activeSection === 'curator-pipeline') {
    return (
      <CuratorPipelineSection
        draft={draft}
        agents={controller.catalog.agents}
        extraBodyDrafts={localDrafts.extraBodyDrafts}
        resetGeneration={localDrafts.resetGeneration}
        disabled={readOnly}
        onUpdateDraft={controller.updateDraft}
        onExtraBodyDraftChange={localDrafts.setExtraBodyDraft}
        onRenameExtraBodyDraft={localDrafts.renameExtraBodyDraft}
      />
    );
  }
  if (activeSection === 'workflow') {
    return (
      <WorkflowQualitySection
        draft={draft}
        baseSettings={state.settings}
        state={state}
        workflowDrafts={localDrafts.workflowDrafts}
        disabled={readOnly}
        onUpdateDraft={controller.updateDraft}
        onWorkflowDraftChange={localDrafts.setWorkflowDraft}
      />
    );
  }
  if (activeSection === 'installation') {
    return <InstallationSection state={state} />;
  }
  return (
    <AgentRolesContent
      active={active}
      controller={controller}
      selectedRole={selectedRole}
      readOnly={readOnly}
      onSelectRole={onSelectRole}
    />
  );
}

function hasInvalidCuratorApiKeyEnv(controller: Controller): boolean {
  const profiles = controller.draft?.curatorPipeline.profiles ?? {};
  return Object.values(profiles).some(
    (profile) =>
      profile.kind === 'openai_compatible' &&
      Boolean(profile.apiKeyEnv) &&
      !isValidEnvVarName(profile.apiKeyEnv ?? ''),
  );
}

function isEditorReadOnly(controller: Controller): boolean {
  const state = controller.loadedState;
  return !state || !state.hostOnline || Boolean(state.loadError) || controller.saving;
}

function updateDraftMap(
  prev: Record<string, LocalFieldDraft>,
  key: string,
  next: LocalFieldDraft | null,
): Record<string, LocalFieldDraft> {
  if (next === null) {
    if (!Object.hasOwn(prev, key)) return prev;
    const copy = { ...prev };
    delete copy[key];
    return copy;
  }
  const existing = prev[key];
  if (existing && existing.raw === next.raw && existing.error === next.error) return prev;
  return { ...prev, [key]: next };
}

function useLocalValidationDrafts() {
  const [extraBodyDrafts, setExtraBodyDrafts] = useState<Record<string, LocalFieldDraft>>({});
  const [workflowDrafts, setWorkflowDrafts] = useState<Record<string, LocalFieldDraft>>({});
  const [resetGeneration, setResetGeneration] = useState(0);

  const setExtraBodyDraft = useCallback((profileId: string, next: LocalFieldDraft | null) => {
    setExtraBodyDrafts((prev) => updateDraftMap(prev, profileId, next));
  }, []);

  const renameExtraBodyDraft = useCallback((oldId: string, newId: string) => {
    setExtraBodyDrafts((prev) => {
      if (!Object.hasOwn(prev, oldId)) return prev;
      const copy = { ...prev };
      copy[newId] = copy[oldId];
      delete copy[oldId];
      return copy;
    });
  }, []);

  const setWorkflowDraft = useCallback((key: string, next: LocalFieldDraft | null) => {
    setWorkflowDrafts((prev) => updateDraftMap(prev, key, next));
  }, []);

  const resetAll = useCallback(() => {
    setExtraBodyDrafts({});
    setWorkflowDrafts({});
    setResetGeneration((prev) => prev + 1);
  }, []);

  const hasLocalErrors =
    Object.keys(extraBodyDrafts).length > 0 || Object.keys(workflowDrafts).length > 0;

  return {
    extraBodyDrafts,
    workflowDrafts,
    resetGeneration,
    hasLocalErrors,
    setExtraBodyDraft,
    renameExtraBodyDraft,
    setWorkflowDraft,
    resetAll,
  };
}

type LocalValidationDrafts = ReturnType<typeof useLocalValidationDrafts>;

function canSaveSettings(controller: Controller, readOnly: boolean, hasLocalErrors: boolean): boolean {
  return (
    !readOnly &&
    controller.operations.length > 0 &&
    controller.emptyOverwritePaths.length === 0 &&
    !hasLocalErrors &&
    !hasInvalidCuratorApiKeyEnv(controller)
  );
}

function workspaceGridStyle(narrow: boolean, railOpen: boolean) {
  if (narrow) return undefined;
  return { gridTemplateColumns: railOpen ? '14rem minmax(0, 1fr)' : 'minmax(0, 1fr)' };
}

function SettingsChrome({
  rail,
  controller,
  canDiscard,
  canSave,
  onDiscard,
  onReload,
}: {
  rail: ReturnType<typeof useSidebar>;
  controller: Controller;
  canDiscard: boolean;
  canSave: boolean;
  onDiscard: () => void;
  onReload: () => void;
}) {
  return (
    <>
      <SettingsActionBar
        rail={rail}
        state={controller.loadedState}
        dirtyCount={controller.operations.length}
        canDiscard={canDiscard}
        canSave={canSave}
        saving={controller.saving}
        validating={controller.validating}
        diffOpen={controller.diffOpen}
        onToggleDiff={controller.toggleDiff}
        onDiscard={onDiscard}
        onReload={onReload}
        onSave={() => void controller.runSave()}
      />
      <SettingsBanners
        state={controller.loadedState}
        conflict={controller.externalConflict}
        protectionRestoreError={controller.protectionRestoreError}
        durabilityWarning={controller.durabilityWarning}
        saveNotice={controller.saveNotice}
        errorNotice={controller.errorNotice}
        validation={controller.validation}
        removedExtraArgs={controller.removedExtraArgs}
        onRefreshHost={controller.refreshHostStatus}
        onReloadFromDisk={onReload}
        onInspectFresh={() => void controller.inspectFreshConflict()}
        onApplyClears={controller.applyClears}
        onToggleRemoveExtraArgs={controller.toggleRemoveExtraArgs}
      />
      <SettingsDiffPanel
        open={controller.diffOpen}
        validation={controller.validation}
        onClose={controller.toggleDiff}
      />
    </>
  );
}

function SettingsPanelImpl({ active = true }: { active?: boolean }) {
  const controller = useSettingsController(active);
  const rail = useSidebar('settings', 'left');
  const narrow = useNarrowCockpit();
  const [activeSection, setActiveSection] = useState<SettingsSectionId>('roles');
  const [selectedRole, setSelectedRole] = useState<string>('worker');
  const localDrafts = useLocalValidationDrafts();
  const { resetAll } = localDrafts;
  useEffect(() => {
    if (controller.saveNotice) resetAll();
  }, [controller.saveNotice, resetAll]);
  const handleDiscard = useCallback(() => {
    resetAll();
    controller.discardDraft();
  }, [controller, resetAll]);
  const handleReload = useCallback(() => {
    resetAll();
    controller.reloadFromDisk();
  }, [controller, resetAll]);
  const readOnly = isEditorReadOnly(controller);
  const profileCount = Object.keys(controller.draft?.curatorPipeline.profiles ?? {}).length;

  return (
    <div
      className={settingsShell}
      data-testid="settings-panel"
      data-narrow={narrow ? 'true' : 'false'}
    >
      <SettingsChrome
        rail={rail}
        controller={controller}
        canDiscard={controller.operations.length > 0 || localDrafts.hasLocalErrors}
        canSave={canSaveSettings(controller, readOnly, localDrafts.hasLocalErrors)}
        onDiscard={handleDiscard}
        onReload={handleReload}
      />
      <div className={workspaceGrid} style={workspaceGridStyle(narrow, rail.open)}>
        <SettingsSectionRail
          open={rail.open}
          narrow={narrow}
          activeSection={activeSection}
          selectedRole={selectedRole}
          profileCount={profileCount}
          onSelectSection={setActiveSection}
          onSelectRole={setSelectedRole}
        />
        <div className={mainColumn}>
          <SettingsMainContent
            active={active}
            activeSection={activeSection}
            controller={controller}
            selectedRole={selectedRole}
            readOnly={readOnly}
            localDrafts={localDrafts}
            onSelectRole={setSelectedRole}
          />
        </div>
      </div>
    </div>
  );
}

export const SettingsPanel = memo(SettingsPanelImpl);
