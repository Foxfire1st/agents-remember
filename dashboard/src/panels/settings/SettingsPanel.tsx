import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';

import { useNarrowCockpit } from '../../cockpit/layout';
import { SettingsActionBar, SettingsDiffPanel, SettingsFooter } from './ActionBar';
import { SettingsBanners } from './Banners';
import { CuratorPipelineSection } from './CuratorPipelineSection';
import { isValidEnvVarName, type LocalFieldDraft } from './curatorPipelineModel';
import { FleetOverviewTable, GlobalRoleDefaultsStrip } from './FleetTable';
import { InstallationSection } from './InstallationSection';
import {
  dirtySectionsForOperations,
  isRoleDirty,
  roleMetaFor,
  type SettingsSectionId,
} from './model';
import { RoleEditor } from './RoleEditor';
import { SettingsTabs } from './SettingsTabs';
import {
  hintText,
  masterDetailGrid,
  paneScrollColumn,
  settingsShell,
  tabPanelContainer,
  topHeaderBar,
} from './styles';
import { useSettingsController } from './useSettingsController';
import { WorkflowQualitySection } from './WorkflowQualitySection';

type Controller = ReturnType<typeof useSettingsController>;

function invalidCuratorApiKeyProfiles(controller: Controller): string[] {
  const profiles = controller.draft?.curatorPipeline.profiles ?? {};
  return Object.entries(profiles)
    .filter(
      ([, profile]) =>
        profile.kind === 'openai_compatible' &&
        Boolean(profile.apiKeyEnv) &&
        !isValidEnvVarName(profile.apiKeyEnv ?? ''),
    )
    .map(([id]) => id);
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

function roleIdFromSettingsPath(path: string): string | null {
  const parts = path.split('.');
  if (parts[1] === 'roles' && parts[2]) return parts[2];
  if (parts[1] === 'rolesPerLevel' && parts[3]) return parts[3];
  return null;
}

function extractErrorRoles(controller: Controller): Set<string> {
  const paths = [
    ...controller.emptyOverwritePaths,
    ...(controller.validation?.fieldErrors ?? []).map((issue) => issue.path),
    ...(controller.validation?.catalogErrors ?? []).map((issue) => issue.path),
  ];
  const roles = new Set<string>();
  for (const path of paths) {
    const roleId = roleIdFromSettingsPath(path);
    if (roleId) roles.add(roleId);
  }
  return roles;
}

interface ValidationBlocker {
  section: SettingsSectionId;
  roleId?: string;
  reason: string;
}

function firstValidationBlocker(
  controller: Controller,
  localDrafts: LocalValidationDrafts,
  invalidApiKeys: string[],
): ValidationBlocker | null {
  if (controller.emptyOverwritePaths.length > 0) {
    const roleId = roleIdFromSettingsPath(controller.emptyOverwritePaths[0]) ?? undefined;
    const label = roleId ? roleMetaFor(roleId).label : 'Agent Roles';
    return {
      section: 'roles',
      roleId,
      reason: `Fix empty <overwrite> instructions in ${label} before saving`,
    };
  }
  const extraBodyKeys = Object.keys(localDrafts.extraBodyDrafts);
  if (extraBodyKeys.length > 0) {
    return {
      section: 'curator-pipeline',
      reason: `Fix invalid extraBody JSON in Curator Pipeline (${extraBodyKeys[0]}) before saving`,
    };
  }
  if (invalidApiKeys.length > 0) {
    return {
      section: 'curator-pipeline',
      reason: `Fix invalid apiKeyEnv in Curator Pipeline (${invalidApiKeys[0]}) before saving`,
    };
  }
  const workflowKeys = Object.keys(localDrafts.workflowDrafts);
  if (workflowKeys.length > 0) {
    return {
      section: 'workflow',
      reason: `Fix invalid input in Workflow & Gates (${workflowKeys[0]}) before saving`,
    };
  }
  return null;
}

interface AgentRolesTabProps {
  active: boolean;
  narrow: boolean;
  mobileDetailOpen: boolean;
  controller: Controller;
  selectedRole: string;
  errorRoles: ReadonlySet<string>;
  readOnly: boolean;
  rowRefs: { current: Record<string, HTMLButtonElement | null> };
  onSelectRole: (roleId: string) => void;
  onTraverseRole: (roleId: string) => void;
  onBackToRoles: () => void;
}

function AgentRolesTabContent(props: AgentRolesTabProps) {
  const { draft, loadedState: state } = props.controller;
  if (!draft || !state) return null;
  const showRoster = !props.narrow || !props.mobileDetailOpen;
  const showInspector = !props.narrow || props.mobileDetailOpen;

  return (
    <div className={masterDetailGrid} data-testid="settings-agent-roles-split">
      {showRoster ? (
        <div className={paneScrollColumn} data-testid="settings-roster-pane">
          <GlobalRoleDefaultsStrip
            draft={draft}
            agents={props.controller.catalog.agents}
            preservedExtraArgs={state.preservedExtraArgs}
            disabled={props.readOnly}
            onUpdateDraft={props.controller.updateDraft}
          />
          <FleetOverviewTable
            draft={draft}
            provenance={state.provenance}
            operations={props.controller.operations}
            errorRoles={props.errorRoles}
            selectedRole={props.selectedRole}
            rowRefs={props.rowRefs}
            onSelectRole={props.onSelectRole}
            onTraverseRole={props.onTraverseRole}
          />
        </div>
      ) : null}
      {showInspector ? (
        <div className={paneScrollColumn} data-testid="settings-inspector-pane">
          <RoleEditor
            active={props.active}
            hostOnline={state.hostOnline}
            roleId={props.selectedRole}
            draft={draft}
            catalog={props.controller.catalog}
            catalogGeneration={props.controller.catalogGeneration}
            preservedExtraArgs={state.preservedExtraArgs}
            removedExtraArgs={props.controller.removedExtraArgs}
            provenance={state.provenance}
            availableRepos={state.availableRepos}
            selectedRepo={props.controller.selectedRepo}
            roleDirty={isRoleDirty(props.selectedRole, props.controller.operations)}
            disabled={props.readOnly}
            narrow={props.narrow}
            onBackToRoles={props.onBackToRoles}
            onUpdateDraft={props.controller.updateDraft}
            onRevertRole={props.controller.revertRoleDraft}
            onClearRoleOverrides={props.controller.clearRoleOverrides}
            onToggleRemoveExtraArgs={props.controller.toggleRemoveExtraArgs}
            onSelectRepo={props.controller.selectRepo}
          />
        </div>
      ) : null}
    </div>
  );
}

interface SettingsMainContentProps extends AgentRolesTabProps {
  activeSection: SettingsSectionId;
  localDrafts: LocalValidationDrafts;
}

function SettingsMainContent(props: SettingsMainContentProps) {
  const { draft, loadedState: state } = props.controller;
  if (props.controller.loading && !draft) {
    return (
      <p className={hintText} role="status">
        Loading settings…
      </p>
    );
  }
  if (!draft || !state) return null;
  if (props.activeSection === 'curator-pipeline') {
    return (
      <CuratorPipelineSection
        draft={draft}
        agents={props.controller.catalog.agents}
        operations={props.controller.operations}
        extraBodyDrafts={props.localDrafts.extraBodyDrafts}
        resetGeneration={props.localDrafts.resetGeneration}
        disabled={props.readOnly}
        onUpdateDraft={props.controller.updateDraft}
        onExtraBodyDraftChange={props.localDrafts.setExtraBodyDraft}
        onRenameExtraBodyDraft={props.localDrafts.renameExtraBodyDraft}
      />
    );
  }
  if (props.activeSection === 'workflow') {
    return (
      <WorkflowQualitySection
        draft={draft}
        baseSettings={state.settings}
        state={state}
        workflowDrafts={props.localDrafts.workflowDrafts}
        disabled={props.readOnly}
        onUpdateDraft={props.controller.updateDraft}
        onWorkflowDraftChange={props.localDrafts.setWorkflowDraft}
      />
    );
  }
  if (props.activeSection === 'installation') {
    return <InstallationSection state={state} />;
  }
  return <AgentRolesTabContent {...props} />;
}

function useDerivedPanelChrome(controller: Controller, localDrafts: LocalValidationDrafts) {
  const readOnly = isEditorReadOnly(controller);
  const invalidApiKeys = useMemo(() => invalidCuratorApiKeyProfiles(controller), [controller]);
  const errorRoles = useMemo(() => extractErrorRoles(controller), [controller]);
  const dirtySections = useMemo(
    () => dirtySectionsForOperations(controller.operations),
    [controller.operations],
  );
  const errorSections: Record<SettingsSectionId, boolean> = {
    roles: errorRoles.size > 0,
    'curator-pipeline':
      Object.keys(localDrafts.extraBodyDrafts).length > 0 || invalidApiKeys.length > 0,
    workflow: Object.keys(localDrafts.workflowDrafts).length > 0,
    installation: false,
  };
  const blocker = firstValidationBlocker(controller, localDrafts, invalidApiKeys);
  const canSave = !readOnly && controller.operations.length > 0 && blocker === null;
  const canDiscard = controller.operations.length > 0 || localDrafts.hasLocalErrors;
  const profileCount = Object.keys(controller.draft?.curatorPipeline.profiles ?? {}).length;
  return {
    readOnly,
    errorRoles,
    dirtySections,
    errorSections,
    blocker,
    canSave,
    canDiscard,
    profileCount,
  };
}

function useTabPanelScrollHandoff(activeSection: SettingsSectionId, mobileDetailOpen: boolean) {
  const tabPanelRef = useRef<HTMLDivElement | null>(null);
  const savedRosterScrollRef = useRef(0);
  const prevStateRef = useRef<{ section: SettingsSectionId; detailOpen: boolean }>({
    section: activeSection,
    detailOpen: mobileDetailOpen,
  });

  const rememberRosterScroll = useCallback(() => {
    savedRosterScrollRef.current = tabPanelRef.current?.scrollTop ?? 0;
  }, []);

  useLayoutEffect(() => {
    const el = tabPanelRef.current;
    const prev = prevStateRef.current;
    prevStateRef.current = { section: activeSection, detailOpen: mobileDetailOpen };
    if (!el) return;
    if (prev.section !== activeSection) {
      savedRosterScrollRef.current = 0;
      el.scrollTop = 0;
      return;
    }
    if (!prev.detailOpen && mobileDetailOpen) {
      el.scrollTop = 0;
      return;
    }
    if (prev.detailOpen && !mobileDetailOpen) {
      el.scrollTop = savedRosterScrollRef.current;
    }
  }, [activeSection, mobileDetailOpen]);

  return { tabPanelRef, rememberRosterScroll };
}

function usePanelNavigation(narrow: boolean, blocker: ValidationBlocker | null) {
  const [activeSection, setActiveSection] = useState<SettingsSectionId>('roles');
  const [selectedRole, setSelectedRole] = useState<string>('worker');
  const [mobileDetailOpen, setMobileDetailOpen] = useState(false);
  const roleRowRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const { tabPanelRef, rememberRosterScroll } = useTabPanelScrollHandoff(
    activeSection,
    mobileDetailOpen,
  );

  const selectSection = useCallback((section: SettingsSectionId) => {
    setActiveSection(section);
    if (section !== 'roles') setMobileDetailOpen(false);
  }, []);

  const selectRole = useCallback(
    (roleId: string) => {
      setSelectedRole(roleId);
      if (narrow) {
        rememberRosterScroll();
        setMobileDetailOpen(true);
      }
    },
    [narrow, rememberRosterScroll],
  );

  const backToRoles = useCallback(() => {
    setMobileDetailOpen(false);
    window.setTimeout(() => {
      roleRowRefs.current[selectedRole]?.focus({ preventScroll: true });
    }, 0);
  }, [selectedRole]);

  const jumpToError = useCallback(() => {
    if (!blocker) return;
    setActiveSection(blocker.section);
    if (blocker.section === 'roles' && blocker.roleId) {
      setSelectedRole(blocker.roleId);
      if (narrow) {
        rememberRosterScroll();
        setMobileDetailOpen(true);
      }
    }
  }, [blocker, narrow, rememberRosterScroll]);

  return {
    activeSection,
    selectedRole,
    mobileDetailOpen,
    roleRowRefs,
    tabPanelRef,
    selectSection,
    selectRole,
    setSelectedRole,
    backToRoles,
    jumpToError,
  };
}

function SettingsTopChrome({
  controller,
  chrome,
  nav,
  diffTriggerRef,
  onDiscard,
  onReload,
  onCloseDiff,
}: {
  controller: Controller;
  chrome: ReturnType<typeof useDerivedPanelChrome>;
  nav: ReturnType<typeof usePanelNavigation>;
  diffTriggerRef: { current: HTMLButtonElement | null };
  onDiscard: () => void;
  onReload: () => void;
  onCloseDiff: () => void;
}) {
  return (
    <>
      <header className={topHeaderBar}>
        <SettingsTabs
          activeSection={nav.activeSection}
          profileCount={chrome.profileCount}
          dirtySections={chrome.dirtySections}
          errorSections={chrome.errorSections}
          onSelectSection={nav.selectSection}
        />
        <SettingsActionBar
          state={controller.loadedState}
          catalog={controller.catalog}
          catalogRefreshing={controller.catalogRefreshing}
          dirtyCount={controller.operations.length}
          canDiscard={chrome.canDiscard}
          canSave={chrome.canSave}
          saveBlockedReason={chrome.blocker?.reason ?? null}
          saving={controller.saving}
          validating={controller.validating}
          diffOpen={controller.diffOpen}
          diffTriggerRef={diffTriggerRef}
          onRefreshCatalog={controller.refreshCatalog}
          onToggleDiff={controller.toggleDiff}
          onDiscard={onDiscard}
          onReload={onReload}
          onSave={() => void controller.runSave()}
          onJumpToError={chrome.blocker ? nav.jumpToError : undefined}
        />
      </header>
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
        onClose={onCloseDiff}
      />
    </>
  );
}

function SettingsPanelImpl({ active = true }: { active?: boolean }) {
  const controller = useSettingsController(active);
  const narrow = useNarrowCockpit();
  const localDrafts = useLocalValidationDrafts();
  const diffTriggerRef = useRef<HTMLButtonElement | null>(null);
  const chrome = useDerivedPanelChrome(controller, localDrafts);
  const nav = usePanelNavigation(narrow, chrome.blocker);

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

  const handleCloseDiff = useCallback(() => {
    controller.toggleDiff();
    window.setTimeout(() => diffTriggerRef.current?.focus(), 0);
  }, [controller]);

  return (
    <div
      className={settingsShell}
      data-testid="settings-panel"
      data-narrow={narrow ? 'true' : 'false'}
    >
      <SettingsTopChrome
        controller={controller}
        chrome={chrome}
        nav={nav}
        diffTriggerRef={diffTriggerRef}
        onDiscard={handleDiscard}
        onReload={handleReload}
        onCloseDiff={handleCloseDiff}
      />
      <div
        ref={nav.tabPanelRef}
        id={`settings-tabpanel-${nav.activeSection}`}
        role="tabpanel"
        aria-labelledby={`settings-tab-${nav.activeSection}`}
        className={tabPanelContainer}
      >
        <SettingsMainContent
          active={active}
          narrow={narrow}
          mobileDetailOpen={nav.mobileDetailOpen}
          activeSection={nav.activeSection}
          controller={controller}
          selectedRole={nav.selectedRole}
          errorRoles={chrome.errorRoles}
          readOnly={chrome.readOnly}
          localDrafts={localDrafts}
          rowRefs={nav.roleRowRefs}
          onSelectRole={nav.selectRole}
          onTraverseRole={nav.setSelectedRole}
          onBackToRoles={nav.backToRoles}
        />
      </div>
      <SettingsFooter state={controller.loadedState} catalog={controller.catalog} narrow={narrow} />
    </div>
  );
}

export const SettingsPanel = memo(SettingsPanelImpl);
