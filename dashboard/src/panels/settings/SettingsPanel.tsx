import { memo, useState } from 'react';

import { useNarrowCockpit } from '../../cockpit/layout';
import { useSidebar } from '../../grammar/SidebarToggle';
import { SettingsActionBar, SettingsDiffPanel } from './ActionBar';
import { SettingsBanners } from './Banners';
import { FleetOverviewTable, GlobalRoleDefaultsStrip } from './FleetTable';
import { SETTINGS_ROLES } from './model';
import { RoleEditor } from './RoleEditor';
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

type Controller = ReturnType<typeof useSettingsController>;

function SettingsSectionRail({
  open,
  narrow,
  selectedRole,
  onSelectRole,
}: {
  open: boolean;
  narrow: boolean;
  selectedRole: string;
  onSelectRole: (roleId: string) => void;
}) {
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
      <h2 className={railHeading}>Sections</h2>
      <button type="button" className={railNavButton({ active: true })} aria-current="page">
        <span>Agent Roles</span>
        <span>{SETTINGS_ROLES.length}</span>
      </button>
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
    </aside>
  );
}

function SettingsMainContent({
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
  if (controller.loading && !draft) {
    return (
      <p className={hintText} role="status">
        Loading settings…
      </p>
    );
  }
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

function isEditorReadOnly(controller: Controller): boolean {
  const state = controller.loadedState;
  return !state || !state.hostOnline || Boolean(state.loadError) || controller.saving;
}

function SettingsPanelImpl({ active = true }: { active?: boolean }) {
  const controller = useSettingsController(active);
  const rail = useSidebar('settings', 'left');
  const narrow = useNarrowCockpit();
  const [selectedRole, setSelectedRole] = useState<string>('worker');
  const readOnly = isEditorReadOnly(controller);
  const canSave =
    !readOnly &&
    controller.operations.length > 0 &&
    controller.emptyOverwritePaths.length === 0;
  const gridStyle = narrow
    ? undefined
    : { gridTemplateColumns: rail.open ? '14rem minmax(0, 1fr)' : 'minmax(0, 1fr)' };

  return (
    <div
      className={settingsShell}
      data-testid="settings-panel"
      data-narrow={narrow ? 'true' : 'false'}
    >
      <SettingsActionBar
        rail={rail}
        state={controller.loadedState}
        dirtyCount={controller.operations.length}
        canSave={canSave}
        saving={controller.saving}
        validating={controller.validating}
        diffOpen={controller.diffOpen}
        onToggleDiff={controller.toggleDiff}
        onDiscard={controller.discardDraft}
        onReload={controller.reloadFromDisk}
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
        onReloadFromDisk={controller.reloadFromDisk}
        onInspectFresh={() => void controller.inspectFreshConflict()}
        onApplyClears={controller.applyClears}
        onToggleRemoveExtraArgs={controller.toggleRemoveExtraArgs}
      />
      <SettingsDiffPanel
        open={controller.diffOpen}
        validation={controller.validation}
        onClose={controller.toggleDiff}
      />
      <div className={workspaceGrid} style={gridStyle}>
        <SettingsSectionRail
          open={rail.open}
          narrow={narrow}
          selectedRole={selectedRole}
          onSelectRole={setSelectedRole}
        />
        <div className={mainColumn}>
          <SettingsMainContent
            active={active}
            controller={controller}
            selectedRole={selectedRole}
            readOnly={readOnly}
            onSelectRole={setSelectedRole}
          />
        </div>
      </div>
    </div>
  );
}

export const SettingsPanel = memo(SettingsPanelImpl);
