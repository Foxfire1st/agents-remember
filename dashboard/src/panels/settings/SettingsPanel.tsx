import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';

import { useNarrowCockpit } from '../../cockpit/layout';
import { SettingsActionBar, SettingsDiffPanel, SettingsFooter } from './ActionBar';
import { SettingsBanners } from './Banners';
import {
  CuratorPipelineSection,
  INITIAL_ADD_PROFILE_DRAFT,
  type AddProfileDraft,
  type ProfileJumpRequest,
} from './CuratorPipelineSection';
import { isValidEnvVarName, type LocalFieldDraft } from './curatorPipelineModel';
import { restoreTriggerFocus } from './DetailSubpage';
import {
  FleetOverviewTable,
  GlobalRoleDefaultsStrip,
  INITIAL_GLOBAL_DEFAULTS_DRAFT,
  type GlobalDefaultsDraft,
} from './FleetTable';
import { InstallationSection } from './InstallationSection';
import {
  dirtySectionsForOperations,
  isRoleDirty,
  roleMetaFor,
  type SettingsSectionId,
} from './model';
import { RoleEditor, type RoleErrorJumpRequest } from './RoleEditor';
import { SettingsTabs } from './SettingsTabs';
import {
  hintText,
  settingsShell,
  singleColumnStack,
  tabPanelContainer,
  topHeaderBar,
  topHeaderInner,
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

function useLocalValidationDrafts(onLocalEdit: () => void) {
  const [extraBodyDrafts, setExtraBodyDrafts] = useState<Record<string, LocalFieldDraft>>({});
  const [workflowDrafts, setWorkflowDrafts] = useState<Record<string, LocalFieldDraft>>({});
  const [resetGeneration, setResetGeneration] = useState(0);

  const setExtraBodyDraft = useCallback(
    (profileId: string, next: LocalFieldDraft | null) => {
      onLocalEdit();
      setExtraBodyDrafts((prev) => updateDraftMap(prev, profileId, next));
    },
    [onLocalEdit],
  );

  const renameExtraBodyDraft = useCallback((oldId: string, newId: string) => {
    setExtraBodyDrafts((prev) => {
      if (!Object.hasOwn(prev, oldId)) return prev;
      const copy = { ...prev };
      copy[newId] = copy[oldId];
      delete copy[oldId];
      return copy;
    });
  }, []);

  const setWorkflowDraft = useCallback(
    (key: string, next: LocalFieldDraft | null) => {
      onLocalEdit();
      setWorkflowDrafts((prev) => updateDraftMap(prev, key, next));
    },
    [onLocalEdit],
  );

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

const WORKFLOW_FIELD_ARIA_LABELS: Readonly<Record<string, string>> = {
  maxRounds: 'Max review rounds',
  roleMessageLimit: 'Role message character limit',
  commitCheckTimeoutSeconds: 'Commit check timeout seconds',
  memoryCapBytes: 'Quality gate memory cap in bytes',
};

interface ValidationBlocker {
  section: SettingsSectionId;
  roleId?: string;
  roleSection?: 'base' | 'stepup' | 'advanced';
  roleTargetLabel?: string;
  profileId?: string;
  profileFocusField?: 'extraBody' | 'apiKeyEnv';
  workflowTargetLabel?: string;
  reason: string;
}

function roleOverwriteBlocker(path: string): ValidationBlocker {
  const parts = path.split('.');
  const roleId = roleIdFromSettingsPath(path) ?? undefined;
  const label = roleId ? roleMetaFor(roleId).label : 'Agent Roles';
  if (parts[1] === 'rolesPerLevel' && parts[2] && roleId) {
    return {
      section: 'roles',
      roleId,
      roleSection: 'advanced',
      roleTargetLabel: `${label} ${parts[2]} override instructions`,
      reason: `Fix empty <overwrite> instructions in ${label} before saving`,
    };
  }
  if (parts[1] === 'roles' && parts[3] === 'stepUp' && roleId) {
    return {
      section: 'roles',
      roleId,
      roleSection: 'stepup',
      roleTargetLabel: `${label} step-up instructions`,
      reason: `Fix empty <overwrite> instructions in ${label} before saving`,
    };
  }
  return {
    section: 'roles',
    roleId,
    roleSection: 'base',
    roleTargetLabel: `${label} instructions`,
    reason: `Fix empty <overwrite> instructions in ${label} before saving`,
  };
}

function firstValidationBlocker(
  controller: Controller,
  localDrafts: LocalValidationDrafts,
  invalidApiKeys: string[],
): ValidationBlocker | null {
  if (controller.emptyOverwritePaths.length > 0) {
    return roleOverwriteBlocker(controller.emptyOverwritePaths[0]);
  }
  const extraBodyKeys = Object.keys(localDrafts.extraBodyDrafts);
  if (extraBodyKeys.length > 0) {
    return {
      section: 'curator-pipeline',
      profileId: extraBodyKeys[0],
      profileFocusField: 'extraBody',
      reason: `Fix invalid extraBody JSON in Curator Pipeline (${extraBodyKeys[0]}) before saving`,
    };
  }
  if (invalidApiKeys.length > 0) {
    return {
      section: 'curator-pipeline',
      profileId: invalidApiKeys[0],
      profileFocusField: 'apiKeyEnv',
      reason: `Fix invalid apiKeyEnv in Curator Pipeline (${invalidApiKeys[0]}) before saving`,
    };
  }
  const workflowKeys = Object.keys(localDrafts.workflowDrafts);
  if (workflowKeys.length > 0) {
    return {
      section: 'workflow',
      workflowTargetLabel: WORKFLOW_FIELD_ARIA_LABELS[workflowKeys[0]],
      reason: `Fix invalid input in Workflow & Gates (${workflowKeys[0]}) before saving`,
    };
  }
  return null;
}

function useMenuFormDrafts() {
  const [globalDefaults, setGlobalDefaults] = useState<GlobalDefaultsDraft>(
    INITIAL_GLOBAL_DEFAULTS_DRAFT,
  );
  const [addProfile, setAddProfile] = useState<AddProfileDraft>(INITIAL_ADD_PROFILE_DRAFT);

  const resetAll = useCallback(() => {
    setGlobalDefaults(INITIAL_GLOBAL_DEFAULTS_DRAFT);
    setAddProfile(INITIAL_ADD_PROFILE_DRAFT);
  }, []);

  return {
    globalDefaults,
    addProfile,
    setGlobalDefaults,
    setAddProfile,
    resetAll,
  };
}

type MenuFormDrafts = ReturnType<typeof useMenuFormDrafts>;

interface AgentRolesRosterProps {
  controller: Controller;
  errorRoles: ReadonlySet<string>;
  readOnly: boolean;
  defaultsDraft: GlobalDefaultsDraft;
  rowRefs: { current: Record<string, HTMLButtonElement | null> };
  onDefaultsDraftChange: (next: GlobalDefaultsDraft) => void;
  onOpenRole: (roleId: string) => void;
}

function AgentRolesRoster({
  controller,
  errorRoles,
  readOnly,
  defaultsDraft,
  rowRefs,
  onDefaultsDraftChange,
  onOpenRole,
}: AgentRolesRosterProps) {
  const { draft, loadedState: state } = controller;
  if (!draft || !state) return null;

  return (
    <div className={singleColumnStack} data-testid="settings-agent-roles-column">
      <GlobalRoleDefaultsStrip
        draft={draft}
        agents={controller.catalog.agents}
        preservedExtraArgs={state.preservedExtraArgs}
        disabled={readOnly}
        defaultsDraft={defaultsDraft}
        onDefaultsDraftChange={onDefaultsDraftChange}
        onUpdateDraft={controller.updateDraft}
      />
      <div data-testid="settings-roster-pane">
        <FleetOverviewTable
          draft={draft}
          provenance={state.provenance}
          operations={controller.operations}
          errorRoles={errorRoles}
          rowRefs={rowRefs}
          onSelectRole={onOpenRole}
        />
      </div>
    </div>
  );
}

function RoleDetailView({
  active,
  roleId,
  controller,
  chrome,
  nav,
}: {
  active: boolean;
  roleId: string;
  controller: Controller;
  chrome: ReturnType<typeof useDerivedPanelChrome>;
  nav: ReturnType<typeof usePanelNavigation>;
}) {
  const { draft, loadedState: state } = controller;
  if (!draft || !state) return null;
  return (
    <RoleEditor
      active={active}
      hostOnline={state.hostOnline}
      roleId={roleId}
      draft={draft}
      catalog={controller.catalog}
      catalogGeneration={controller.catalogGeneration}
      preservedExtraArgs={state.preservedExtraArgs}
      removedExtraArgs={controller.removedExtraArgs}
      provenance={state.provenance}
      availableRepos={state.availableRepos}
      selectedRepo={controller.selectedRepo}
      roleDirty={isRoleDirty(roleId, controller.operations)}
      disabled={chrome.readOnly}
      escapeBlocked={!active || controller.diffOpen}
      focusSeq={nav.roleFocusSeq}
      errorJumpRequest={nav.roleErrorJump}
      onBack={nav.closeRoleDetail}
      onUpdateDraft={controller.updateDraft}
      onRevertRole={controller.revertRoleDraft}
      onClearRoleOverrides={controller.clearRoleOverrides}
      onToggleRemoveExtraArgs={controller.toggleRemoveExtraArgs}
      onSelectRepo={controller.selectRepo}
    />
  );
}

interface SettingsMainContentProps {
  active: boolean;
  controller: Controller;
  chrome: ReturnType<typeof useDerivedPanelChrome>;
  nav: ReturnType<typeof usePanelNavigation>;
  localDrafts: LocalValidationDrafts;
  menuDrafts: MenuFormDrafts;
  onCuratorDetailOpenChange: (open: boolean) => void;
}

function SettingsMainContent(props: SettingsMainContentProps) {
  const { active, controller, chrome, nav, localDrafts, menuDrafts } = props;
  const { draft, loadedState: state } = controller;
  if (controller.loading && !draft) {
    return (
      <div className={singleColumnStack}>
        <p className={hintText} role="status">
          Loading settings…
        </p>
      </div>
    );
  }
  if (!draft || !state) return null;
  if (nav.activeSection === 'curator-pipeline') {
    return (
      <CuratorPipelineSection
        active={active}
        draft={draft}
        agents={controller.catalog.agents}
        operations={controller.operations}
        extraBodyDrafts={localDrafts.extraBodyDrafts}
        resetGeneration={localDrafts.resetGeneration}
        disabled={chrome.readOnly}
        escapeBlocked={!active || controller.diffOpen}
        returnToMenuSeq={nav.curatorReturnSeq}
        openProfileRequest={nav.profileJumpRequest}
        addProfileDraft={menuDrafts.addProfile}
        onAddProfileDraftChange={menuDrafts.setAddProfile}
        onConsumeProfileJump={nav.consumeProfileJump}
        onCaptureMenuScroll={nav.captureCuratorMenuScroll}
        onDetailOpenChange={props.onCuratorDetailOpenChange}
        onUpdateDraft={controller.updateDraft}
        onExtraBodyDraftChange={localDrafts.setExtraBodyDraft}
        onRenameExtraBodyDraft={localDrafts.renameExtraBodyDraft}
      />
    );
  }
  if (nav.activeSection === 'workflow') {
    return (
      <WorkflowQualitySection
        draft={draft}
        baseSettings={state.settings}
        state={state}
        workflowDrafts={localDrafts.workflowDrafts}
        errorFocusRequest={nav.workflowFocusRequest}
        disabled={chrome.readOnly}
        onUpdateDraft={controller.updateDraft}
        onWorkflowDraftChange={localDrafts.setWorkflowDraft}
      />
    );
  }
  if (nav.activeSection === 'installation') return <InstallationSection state={state} />;
  if (nav.selectedRole !== null) {
    return (
      <RoleDetailView
        active={active}
        roleId={nav.selectedRole}
        controller={controller}
        chrome={chrome}
        nav={nav}
      />
    );
  }
  return (
    <AgentRolesRoster
      controller={controller}
      errorRoles={chrome.errorRoles}
      readOnly={chrome.readOnly}
      defaultsDraft={menuDrafts.globalDefaults}
      rowRefs={nav.roleRowRefs}
      onDefaultsDraftChange={menuDrafts.setGlobalDefaults}
      onOpenRole={nav.openRole}
    />
  );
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

function useTabPanelScroll(activeSection: SettingsSectionId, inDetail: boolean) {
  const tabPanelRef = useRef<HTMLDivElement | null>(null);
  const prevRef = useRef({ section: activeSection, inDetail });
  const savedMenuScrollRef = useRef<Partial<Record<SettingsSectionId, number>>>({});
  const preCapturedSectionRef = useRef<SettingsSectionId | null>(null);

  const captureMenuScroll = useCallback((section: SettingsSectionId) => {
    const el = tabPanelRef.current;
    if (!el) return;
    savedMenuScrollRef.current[section] = el.scrollTop;
    preCapturedSectionRef.current = section;
  }, []);

  useLayoutEffect(() => {
    const el = tabPanelRef.current;
    const prev = prevRef.current;
    prevRef.current = { section: activeSection, inDetail };
    const preCaptured = preCapturedSectionRef.current;
    preCapturedSectionRef.current = null;
    if (!el) return;
    if (prev.section !== activeSection) {
      if (preCaptured !== activeSection) savedMenuScrollRef.current[activeSection] = 0;
      el.scrollTop = 0;
      return;
    }
    if (!prev.inDetail && inDetail) {
      if (preCaptured !== activeSection) savedMenuScrollRef.current[activeSection] = el.scrollTop;
      el.scrollTop = 0;
    } else if (prev.inDetail && !inDetail) {
      el.scrollTop = savedMenuScrollRef.current[activeSection] ?? 0;
    }
  }, [activeSection, inDetail]);

  return { tabPanelRef, captureMenuScroll };
}

interface ErrorJumpTargets {
  roleErrorJump: RoleErrorJumpRequest | null;
  profileJumpRequest: ProfileJumpRequest | null;
  workflowFocusRequest: { ariaLabel: string; seq: number } | null;
}

const NO_ERROR_JUMPS: ErrorJumpTargets = {
  roleErrorJump: null,
  profileJumpRequest: null,
  workflowFocusRequest: null,
};

function buildJumpTargets(blocker: ValidationBlocker, seq: number): ErrorJumpTargets {
  if (blocker.section === 'roles' && blocker.roleId) {
    return {
      ...NO_ERROR_JUMPS,
      roleErrorJump: {
        roleId: blocker.roleId,
        section: blocker.roleSection ?? 'base',
        targetLabel: blocker.roleTargetLabel ?? `${roleMetaFor(blocker.roleId).label} instructions`,
        seq,
      },
    };
  }
  if (blocker.section === 'curator-pipeline' && blocker.profileId) {
    return {
      ...NO_ERROR_JUMPS,
      profileJumpRequest: { id: blocker.profileId, focusField: blocker.profileFocusField, seq },
    };
  }
  return {
    ...NO_ERROR_JUMPS,
    workflowFocusRequest: blocker.workflowTargetLabel
      ? { ariaLabel: blocker.workflowTargetLabel, seq }
      : null,
  };
}

function useRoleReturnFocusEffect(args: {
  active: boolean;
  activeSection: SettingsSectionId;
  selectedRole: string | null;
  pendingReturnRoleId: string | null;
  roleRowRefs: { current: Record<string, HTMLButtonElement | null> };
  tabPanelRef: { current: HTMLDivElement | null };
  onCleared: () => void;
}) {
  const { active, activeSection, selectedRole, pendingReturnRoleId, roleRowRefs, tabPanelRef, onCleared } = args;
  useEffect(() => {
    if (!pendingReturnRoleId || !active || activeSection !== 'roles' || selectedRole !== null) return;
    restoreTriggerFocus(roleRowRefs.current[pendingReturnRoleId], tabPanelRef.current);
    onCleared();
  }, [active, activeSection, onCleared, pendingReturnRoleId, roleRowRefs, selectedRole, tabPanelRef]);
}

function usePanelNavigation(
  active: boolean,
  blocker: ValidationBlocker | null,
  curatorDetailOpen: boolean,
  setCuratorDetailOpen: (open: boolean) => void,
) {
  const [activeSection, setActiveSection] = useState<SettingsSectionId>('roles');
  const [selectedRole, setSelectedRole] = useState<string | null>(null);
  const [pendingReturnRoleId, setPendingReturnRoleId] = useState<string | null>(null);
  const [roleFocusSeq, setRoleFocusSeq] = useState(0);
  const [curatorReturnSeq, setCuratorReturnSeq] = useState(0);
  const [jumps, setJumps] = useState<ErrorJumpTargets>(NO_ERROR_JUMPS);
  const jumpSeqRef = useRef(0);
  const roleRowRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const inDetail =
    (activeSection === 'roles' && selectedRole !== null) ||
    (activeSection === 'curator-pipeline' && curatorDetailOpen);
  const { tabPanelRef, captureMenuScroll } = useTabPanelScroll(activeSection, inDetail);
  const clearPendingRoleReturn = useCallback(() => setPendingReturnRoleId(null), []);
  useRoleReturnFocusEffect({
    active, activeSection, selectedRole, pendingReturnRoleId, roleRowRefs, tabPanelRef,
    onCleared: clearPendingRoleReturn,
  });

  const closeRoleDetail = useCallback(() => {
    setJumps((prev) => (prev.roleErrorJump ? { ...prev, roleErrorJump: null } : prev));
    setSelectedRole((current) => {
      if (current) setPendingReturnRoleId(current);
      return null;
    });
  }, []);
  const selectSection = useCallback(
    (section: SettingsSectionId) => {
      if (section === activeSection) {
        if (section === 'roles') closeRoleDetail();
        else if (section === 'curator-pipeline') {
          setCuratorDetailOpen(false);
          setCuratorReturnSeq((seq) => seq + 1);
        }
        return;
      }
      setActiveSection(section);
      setSelectedRole(null);
      setCuratorDetailOpen(false);
      setPendingReturnRoleId(null);
      setJumps(NO_ERROR_JUMPS);
    },
    [activeSection, closeRoleDetail, setCuratorDetailOpen],
  );
  const consumeProfileJump = useCallback(() => {
    setJumps((prev) => (prev.profileJumpRequest ? { ...prev, profileJumpRequest: null } : prev));
  }, []);
  const captureCuratorMenuScroll = useCallback(() => captureMenuScroll('curator-pipeline'), [captureMenuScroll]);
  const openRole = useCallback(
    (roleId: string) => {
      captureMenuScroll('roles');
      setJumps((prev) => (prev.roleErrorJump ? { ...prev, roleErrorJump: null } : prev));
      setPendingReturnRoleId(null);
      setSelectedRole(roleId);
      setRoleFocusSeq((seq) => seq + 1);
    },
    [captureMenuScroll],
  );
  const jumpToError = useCallback(() => {
    if (!blocker) return;
    if (blocker.section === activeSection && !inDetail) captureMenuScroll(activeSection);
    jumpSeqRef.current += 1;
    setActiveSection(blocker.section);
    setPendingReturnRoleId(null);
    setJumps(buildJumpTargets(blocker, jumpSeqRef.current));
    const roleId = blocker.section === 'roles' ? (blocker.roleId ?? null) : null;
    setSelectedRole(roleId);
    if (roleId) setRoleFocusSeq((cur) => cur + 1);
  }, [activeSection, blocker, captureMenuScroll, inDetail]);

  return {
    activeSection, selectedRole, roleFocusSeq, curatorReturnSeq, ...jumps, roleRowRefs,
    tabPanelRef, selectSection, consumeProfileJump, captureCuratorMenuScroll, openRole,
    closeRoleDetail, jumpToError,
  };
}

function SettingsTopChrome({
  active,
  controller,
  chrome,
  nav,
  diffTriggerRef,
  onDiscard,
  onReload,
  onCloseDiff,
}: {
  active: boolean;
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
        <div className={topHeaderInner}>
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
          <SettingsTabs
            activeSection={nav.activeSection}
            profileCount={chrome.profileCount}
            dirtySections={chrome.dirtySections}
            errorSections={chrome.errorSections}
            onSelectSection={nav.selectSection}
          />
        </div>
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
        active={active}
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
  const localDrafts = useLocalValidationDrafts(controller.invalidateValidation);
  const menuDrafts = useMenuFormDrafts();
  const diffTriggerRef = useRef<HTMLButtonElement | null>(null);
  const [curatorDetailOpen, setCuratorDetailOpen] = useState(false);
  const chrome = useDerivedPanelChrome(controller, localDrafts);
  const nav = usePanelNavigation(active, chrome.blocker, curatorDetailOpen, setCuratorDetailOpen);

  const { resetAll } = localDrafts;
  const { resetAll: resetMenuDrafts } = menuDrafts;
  useEffect(() => {
    if (controller.saveNotice) resetAll();
  }, [controller.saveNotice, resetAll]);

  const handleDiscard = useCallback(() => {
    resetAll();
    resetMenuDrafts();
    controller.discardDraft();
  }, [controller, resetAll, resetMenuDrafts]);

  const handleReload = useCallback(() => {
    resetAll();
    resetMenuDrafts();
    controller.reloadFromDisk();
  }, [controller, resetAll, resetMenuDrafts]);

  const handleCloseDiff = useCallback(() => {
    controller.closeDiff();
    window.setTimeout(() => diffTriggerRef.current?.focus(), 0);
  }, [controller]);

  return (
    <div
      className={settingsShell}
      data-testid="settings-panel"
      data-narrow={narrow ? 'true' : 'false'}
    >
      <SettingsTopChrome
        active={active}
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
          controller={controller}
          chrome={chrome}
          nav={nav}
          localDrafts={localDrafts}
          menuDrafts={menuDrafts}
          onCuratorDetailOpenChange={setCuratorDetailOpen}
        />
      </div>
      <SettingsFooter state={controller.loadedState} catalog={controller.catalog} narrow={narrow} />
    </div>
  );
}

export const SettingsPanel = memo(SettingsPanelImpl);
