import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';

import type { RoleAgentChoice } from '../../data/paseoCatalog';
import type {
  CuratorProfileKind,
  CuratorProfileSettings,
  EditableSettings,
  SettingsPatchOperation,
} from '../../data/settingsApi';
import { launcherButton, launcherSelect } from '../../grammar/viewTabLook';
import {
  computePromptBudgetReadout,
  createDefaultProfile,
  deleteProfileInDraft,
  findCuratorProfileReferences,
  isValidEnvVarName,
  renameProfileInDraft,
  type CuratorProfileReference,
  type LocalFieldDraft,
} from './curatorPipelineModel';
import { DeleteProfilePanel, RenameProfilePanel } from './CuratorProfileActionPanels';
import { CuratorProfileFields } from './CuratorProfileFields';
import {
  ChevronRightIcon,
  DetailSubpage,
  focusControlByAriaLabel,
  restoreTriggerFocus,
} from './DetailSubpage';
import {
  boundedSelectWrap,
  compactDefaultsBar,
  compactDefaultsEditor,
  destructiveButton,
  ghostActionButton,
  hairlineGroup,
  inlineGrowInput,
  modelSubLine,
  profileListBox,
  profileRow,
  profileSelectButton,
} from './secondaryStyles';
import {
  alarmDot,
  amberDot,
  barGroup,
  chipRow,
  errorText,
  fieldBox,
  fieldLabel,
  hintText,
  inlineInputRow,
  mutedCell,
  rowChevron,
  sectionSurface,
  sectionTitle,
  singleColumnStack,
  statusChip,
  surfaceHeader,
} from './styles';

function isProfileDirty(
  profileId: string,
  operations: readonly SettingsPatchOperation[],
): boolean {
  return operations.some(
    (op) => op.path[1] === 'curatorPipeline' && op.path[2] === 'profiles' && op.path[3] === profileId,
  );
}

function DefaultProfileBar({
  defaultProfile,
  profileIds,
  disabled,
  onChange,
}: {
  defaultProfile: string | undefined;
  profileIds: string[];
  disabled: boolean;
  onChange: (next: string | undefined) => void;
}) {
  const current = defaultProfile ?? '';
  const missing = Boolean(current) && !profileIds.includes(current);
  return (
    <section className={sectionSurface} aria-label="Default Curator Profile">
      <div className={compactDefaultsBar}>
        <div className={barGroup}>
          <span className={sectionTitle}>Default Profile</span>
          <span className={mutedCell} aria-hidden="true">
            ·
          </span>
          <span className={hintText}>Used when a Curator launch leaves profile unset</span>
        </div>
        <div className={boundedSelectWrap}>
          <select
            className={launcherSelect}
            aria-label="Default curator pipeline profile"
            disabled={disabled}
            value={current}
            onChange={(event) => onChange(event.target.value || undefined)}
          >
            <option value="">None (unset)</option>
            {profileIds.map((id) => (
              <option key={id} value={id}>
                {id}
              </option>
            ))}
            {missing ? <option value={current}>{current} (missing profile)</option> : null}
          </select>
        </div>
      </div>
    </section>
  );
}

function AddProfileControls({
  newId,
  newKind,
  disabled,
  inputRef,
  onIdChange,
  onKindChange,
  onSubmit,
  onCancel,
}: {
  newId: string;
  newKind: CuratorProfileKind;
  disabled: boolean;
  inputRef: { current: HTMLInputElement | null };
  onIdChange: (value: string) => void;
  onKindChange: (kind: CuratorProfileKind) => void;
  onSubmit: () => void;
  onCancel: () => void;
}) {
  return (
    <div className={inlineInputRow}>
      <input
        ref={inputRef}
        type="text"
        className={inlineGrowInput}
        aria-label="New curator profile ID"
        placeholder="local-qwen"
        disabled={disabled}
        value={newId}
        onChange={(event) => onIdChange(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === 'Enter' && newId.trim()) {
            event.preventDefault();
            onSubmit();
          }
        }}
      />
      <select
        className={launcherSelect}
        aria-label="New curator profile kind"
        disabled={disabled}
        value={newKind}
        onChange={(event) => onKindChange(event.target.value as CuratorProfileKind)}
        style={{ width: 'auto' }}
      >
        <option value="openai_compatible">openai_compatible</option>
        <option value="host_seat">host_seat</option>
      </select>
      <button
        type="button"
        className={launcherButton({ selected: true })}
        disabled={disabled || !newId.trim()}
        onClick={onSubmit}
      >
        Add profile
      </button>
      <button type="button" className={ghostActionButton} onClick={onCancel}>
        Cancel
      </button>
    </div>
  );
}

export interface AddProfileDraft {
  open: boolean;
  id: string;
  kind: CuratorProfileKind;
  error: string | null;
}

export const INITIAL_ADD_PROFILE_DRAFT: AddProfileDraft = {
  open: false,
  id: '',
  kind: 'openai_compatible',
  error: null,
};

function AddProfileInlineForm({
  existingIds,
  disabled,
  draft,
  inputRef,
  onDraftChange,
  onAdd,
  onCancel,
}: {
  existingIds: readonly string[];
  disabled: boolean;
  draft: AddProfileDraft;
  inputRef: { current: HTMLInputElement | null };
  onDraftChange: (next: AddProfileDraft) => void;
  onAdd: (id: string, kind: CuratorProfileKind) => void;
  onCancel: () => void;
}) {
  const submit = () => {
    const trimmed = draft.id.trim();
    if (!trimmed) {
      onDraftChange({ ...draft, error: 'Profile ID cannot be empty.' });
      return;
    }
    if (existingIds.includes(trimmed)) {
      onDraftChange({ ...draft, error: `Profile "${trimmed}" already exists.` });
      return;
    }
    onAdd(trimmed, draft.kind);
  };

  return (
    <div className={compactDefaultsEditor} data-testid="curator-add-profile-form">
      <div className={hairlineGroup}>
        <span className={fieldLabel}>New curator profile</span>
        <AddProfileControls
          newId={draft.id}
          newKind={draft.kind}
          disabled={disabled}
          inputRef={inputRef}
          onIdChange={(value) => onDraftChange({ ...draft, id: value, error: null })}
          onKindChange={(kind) => onDraftChange({ ...draft, kind })}
          onSubmit={submit}
          onCancel={onCancel}
        />
        {draft.error ? (
          <span role="alert" className={errorText}>
            {draft.error}
          </span>
        ) : null}
      </div>
    </div>
  );
}

function profileSummaryLabel(entry: CuratorProfileSettings): string {
  if (entry.kind === 'host_seat') {
    return `${entry.harness ?? 'unset'}${entry.model ? ` · ${entry.model}` : ''}`;
  }
  return entry.model || entry.baseUrl || 'unconfigured';
}

function ProfileListRow({
  id,
  entry,
  isDefault,
  dirty,
  hasError,
  budgetWarning,
  refCount,
  buttonRef,
  onSelect,
}: {
  id: string;
  entry: CuratorProfileSettings;
  isDefault: boolean;
  dirty: boolean;
  hasError: boolean;
  budgetWarning: string | null;
  refCount: number;
  buttonRef: (el: HTMLButtonElement | null) => void;
  onSelect: () => void;
}) {
  return (
    <div className={profileRow} data-selected="false">
      <div className={fieldBox} style={{ gap: '0.14rem' }}>
        <button
          ref={buttonRef}
          type="button"
          className={profileSelectButton}
          data-testid={`curator-profile-select-${id}`}
          onClick={onSelect}
        >
          <span>{id}</span>
          {hasError ? (
            <span className={alarmDot} aria-label="validation error">
              ●
            </span>
          ) : dirty ? (
            <span className={amberDot} aria-label="unsaved changes">
              ●
            </span>
          ) : null}
        </button>
        <span className={modelSubLine}>{profileSummaryLabel(entry)}</span>
      </div>
      <div className={chipRow}>
        <span className={statusChip({ tone: 'info' })}>{entry.kind}</span>
        {isDefault ? <span className={statusChip({ tone: 'live' })}>default</span> : null}
        {budgetWarning ? (
          <span
            className={statusChip({ tone: 'warn' })}
            title={budgetWarning}
            data-testid={`curator-profile-budget-warning-${id}`}
          >
            low budget
          </span>
        ) : null}
        {refCount > 0 ? (
          <span className={statusChip({ tone: 'warn' })}>
            {refCount} {refCount === 1 ? 'ref' : 'refs'}
          </span>
        ) : null}
        <span className={rowChevron({ selected: false })} aria-hidden="true">
          <ChevronRightIcon />
        </span>
      </div>
    </div>
  );
}

function ProfileRosterList({
  draft,
  profileIds,
  operations,
  extraBodyDrafts,
  rowRefs,
  onSelect,
}: {
  draft: EditableSettings;
  profileIds: string[];
  operations: readonly SettingsPatchOperation[];
  extraBodyDrafts: Record<string, LocalFieldDraft>;
  rowRefs: { current: Record<string, HTMLButtonElement | null> };
  onSelect: (id: string) => void;
}) {
  const profiles = draft.curatorPipeline.profiles ?? {};
  if (profileIds.length === 0) {
    return (
      <div className={compactDefaultsBar}>
        <span className={hintText}>
          No Curator Pipeline profiles configured yet. Use &ldquo;+ Add profile&rdquo; to create an
          openai_compatible or host_seat profile.
        </span>
      </div>
    );
  }
  return (
    <div className={profileListBox} data-testid="curator-profiles-list">
      {profileIds.map((id) => {
        const entry = profiles[id];
        const hasError =
          Object.hasOwn(extraBodyDrafts, id) ||
          (entry.kind === 'openai_compatible' &&
            Boolean(entry.apiKeyEnv) &&
            !isValidEnvVarName(entry.apiKeyEnv ?? ''));
        const budgetWarning = computePromptBudgetReadout(entry).error;
        return (
          <ProfileListRow
            key={id}
            id={id}
            entry={entry}
            isDefault={draft.curatorPipeline.defaultProfile === id}
            dirty={isProfileDirty(id, operations)}
            hasError={hasError}
            budgetWarning={budgetWarning}
            refCount={findCuratorProfileReferences(draft, id).length}
            buttonRef={(el) => {
              rowRefs.current[id] = el;
            }}
            onSelect={() => onSelect(id)}
          />
        );
      })}
    </div>
  );
}

interface ProfileRosterColumnProps {
  draft: EditableSettings;
  profileIds: string[];
  addDraft: AddProfileDraft;
  addInputRef: { current: HTMLInputElement | null };
  operations: readonly SettingsPatchOperation[];
  extraBodyDrafts: Record<string, LocalFieldDraft>;
  disabled: boolean;
  rowRefs: { current: Record<string, HTMLButtonElement | null> };
  onToggleAdd: () => void;
  onAddDraftChange: (next: AddProfileDraft) => void;
  onSelect: (id: string) => void;
  onAdd: (id: string, kind: CuratorProfileKind) => void;
  onDefaultChange: (next: string | undefined) => void;
}

function ProfileRosterColumn(props: ProfileRosterColumnProps) {
  const { draft, profileIds, addDraft, addInputRef, disabled } = props;
  return (
    <div className={singleColumnStack} data-testid="settings-curator-pipeline-section">
      <DefaultProfileBar
        defaultProfile={draft.curatorPipeline.defaultProfile}
        profileIds={profileIds}
        disabled={disabled}
        onChange={props.onDefaultChange}
      />
      <section className={sectionSurface} aria-label="Curator Pipeline Profiles">
        <div className={surfaceHeader}>
          <div className={barGroup}>
            <h2 className={sectionTitle}>Curator Profiles</h2>
            <span className={statusChip({ tone: 'quiet' })}>
              {profileIds.length} {profileIds.length === 1 ? 'profile' : 'profiles'}
            </span>
          </div>
          <button
            type="button"
            className={ghostActionButton}
            aria-expanded={addDraft.open}
            data-testid="curator-add-profile-toggle"
            disabled={disabled}
            onClick={props.onToggleAdd}
          >
            {addDraft.open ? 'Cancel' : '+ Add profile'}
          </button>
        </div>
        <ProfileRosterList
          draft={draft}
          profileIds={profileIds}
          operations={props.operations}
          extraBodyDrafts={props.extraBodyDrafts}
          rowRefs={props.rowRefs}
          onSelect={props.onSelect}
        />
        {addDraft.open ? (
          <AddProfileInlineForm
            existingIds={profileIds}
            disabled={disabled}
            draft={addDraft}
            inputRef={addInputRef}
            onDraftChange={props.onAddDraftChange}
            onAdd={props.onAdd}
            onCancel={() => props.onAddDraftChange(INITIAL_ADD_PROFILE_DRAFT)}
          />
        ) : null}
      </section>
    </div>
  );
}

interface SelectedProfileDetailProps {
  selectedId: string;
  activeProfile: CuratorProfileSettings;
  profileIds: string[];
  draft: EditableSettings;
  agents: RoleAgentChoice[];
  extraBodyDrafts: Record<string, LocalFieldDraft>;
  resetGeneration: number;
  disabled: boolean;
  escapeBlocked?: boolean;
  focusSeq?: number;
  advancedForceOpenSeq?: number;
  actionMode: 'none' | 'rename' | 'delete';
  onSetActionMode: (mode: 'none' | 'rename' | 'delete') => void;
  onSelectId: (id: string | null) => void;
  onBack: () => void;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
  onExtraBodyDraftChange: (profileId: string, next: LocalFieldDraft | null) => void;
  onRenameExtraBodyDraft: (oldId: string, newId: string) => void;
}

function ProfileActionPanel({
  selectedId,
  profileIds,
  refs,
  resetGeneration,
  disabled,
  actionMode,
  onSetActionMode,
  onSelectId,
  onUpdateDraft,
  onExtraBodyDraftChange,
  onRenameExtraBodyDraft,
}: Pick<
  SelectedProfileDetailProps,
  | 'selectedId'
  | 'profileIds'
  | 'resetGeneration'
  | 'disabled'
  | 'actionMode'
  | 'onSetActionMode'
  | 'onSelectId'
  | 'onUpdateDraft'
  | 'onExtraBodyDraftChange'
  | 'onRenameExtraBodyDraft'
> & {
  refs: CuratorProfileReference[];
}) {
  if (actionMode === 'rename') {
    return (
      <RenameProfilePanel
        key={`${selectedId}:${resetGeneration}`}
        profileId={selectedId}
        existingIds={profileIds}
        refs={refs}
        disabled={disabled}
        onRename={(newId, updateRefs) => {
          onRenameExtraBodyDraft(selectedId, newId);
          onUpdateDraft((next) => renameProfileInDraft(next, selectedId, newId, updateRefs));
          onSelectId(newId);
          onSetActionMode('none');
        }}
        onCancel={() => onSetActionMode('none')}
      />
    );
  }
  if (actionMode === 'delete') {
    return (
      <DeleteProfilePanel
        key={`${selectedId}:${resetGeneration}`}
        profileId={selectedId}
        otherIds={profileIds.filter((id) => id !== selectedId)}
        refs={refs}
        disabled={disabled}
        onDelete={(replacement) => {
          onExtraBodyDraftChange(selectedId, null);
          onUpdateDraft((next) => deleteProfileInDraft(next, selectedId, replacement));
          onSelectId(null);
          onSetActionMode('none');
        }}
        onCancel={() => onSetActionMode('none')}
      />
    );
  }
  return null;
}

function ProfileDetailActions({
  kind,
  actionMode,
  disabled,
  onKindChange,
  onSetActionMode,
}: {
  kind: CuratorProfileKind;
  actionMode: 'none' | 'rename' | 'delete';
  disabled: boolean;
  onKindChange: (kind: CuratorProfileKind) => void;
  onSetActionMode: (mode: 'none' | 'rename' | 'delete') => void;
}) {
  return (
    <>
      <select
        className={launcherSelect}
        aria-label="Edit profile kind"
        disabled={disabled}
        value={kind}
        onChange={(event) => onKindChange(event.target.value as CuratorProfileKind)}
        style={{ width: 'auto' }}
      >
        <option value="openai_compatible">openai_compatible</option>
        <option value="host_seat">host_seat</option>
      </select>
      <button
        type="button"
        className={launcherButton({ selected: actionMode === 'rename' })}
        disabled={disabled}
        onClick={() => onSetActionMode(actionMode === 'rename' ? 'none' : 'rename')}
      >
        Rename
      </button>
      <button
        type="button"
        className={destructiveButton}
        disabled={disabled}
        onClick={() => onSetActionMode(actionMode === 'delete' ? 'none' : 'delete')}
      >
        Delete
      </button>
    </>
  );
}

function SelectedProfileDetail(props: SelectedProfileDetailProps) {
  const { selectedId, activeProfile, draft, disabled, onUpdateDraft, onExtraBodyDraftChange } =
    props;
  const activeRefs = findCuratorProfileReferences(draft, selectedId);
  const handleKindChange = (kind: CuratorProfileKind) => {
    onExtraBodyDraftChange(selectedId, null);
    onUpdateDraft((next) => {
      if (!next.curatorPipeline.profiles) return;
      next.curatorPipeline.profiles[selectedId] = createDefaultProfile(kind);
    });
  };
  return (
    <DetailSubpage
      title={selectedId}
      titleTestId="curator-inspector-title"
      ariaLabel={`Edit Curator profile ${selectedId}`}
      testId="curator-profile-editor"
      backLabel="← Back to Curator Profiles"
      backTestId="curator-back-to-profiles"
      escapeBlocked={props.escapeBlocked}
      focusSeq={props.focusSeq}
      onBack={props.onBack}
      headerActions={
        <ProfileDetailActions
          kind={activeProfile.kind}
          actionMode={props.actionMode}
          disabled={disabled}
          onKindChange={handleKindChange}
          onSetActionMode={props.onSetActionMode}
        />
      }
    >
      <ProfileActionPanel
        selectedId={selectedId}
        profileIds={props.profileIds}
        refs={activeRefs}
        resetGeneration={props.resetGeneration}
        disabled={disabled}
        actionMode={props.actionMode}
        onSetActionMode={props.onSetActionMode}
        onSelectId={props.onSelectId}
        onUpdateDraft={onUpdateDraft}
        onExtraBodyDraftChange={onExtraBodyDraftChange}
        onRenameExtraBodyDraft={props.onRenameExtraBodyDraft}
      />
      <CuratorProfileFields
        profileId={selectedId}
        profile={activeProfile}
        agents={props.agents}
        customHarnesses={draft.harnesses}
        invalidExtraBodyDraft={props.extraBodyDrafts[selectedId]}
        resetGeneration={props.resetGeneration}
        advancedForceOpenSeq={props.advancedForceOpenSeq}
        disabled={disabled}
        onChange={(nextProfile) =>
          onUpdateDraft((next) => {
            if (!next.curatorPipeline.profiles) next.curatorPipeline.profiles = {};
            next.curatorPipeline.profiles[selectedId] = nextProfile;
          })
        }
        onExtraBodyDraftChange={onExtraBodyDraftChange}
      />
    </DetailSubpage>
  );
}

export interface ProfileJumpRequest {
  id: string;
  focusField?: 'extraBody' | 'apiKeyEnv';
  seq: number;
}

interface PendingProfileFocus {
  profileId: string;
  ariaLabel: string;
  seq: number;
}

function profileJumpFocusLabel(
  focusField: ProfileJumpRequest['focusField'],
): string | null {
  if (focusField === 'extraBody') return 'Profile extraBody JSON';
  if (focusField === 'apiKeyEnv') return 'Profile apiKeyEnv';
  return null;
}

function initialPendingFocus(
  profiles: Record<string, CuratorProfileSettings>,
  request: ProfileJumpRequest | null | undefined,
): PendingProfileFocus | null {
  const id = resolveJumpProfileId(profiles, request);
  const ariaLabel = request ? profileJumpFocusLabel(request.focusField) : null;
  if (!id || !ariaLabel || !request) return null;
  return { profileId: id, ariaLabel, seq: request.seq };
}

function resolveJumpProfileId(
  profiles: Record<string, CuratorProfileSettings>,
  request: ProfileJumpRequest | null | undefined,
): string | null {
  return request && Object.hasOwn(profiles, request.id) ? request.id : null;
}

function useProfileFocusEffects(args: {
  active: boolean;
  effectiveId: string | null;
  pendingFocus: PendingProfileFocus | null;
  pendingReturnFocusId: string | null;
  rowRefs: { current: Record<string, HTMLButtonElement | null> };
  openProfileRequest: ProfileJumpRequest | null | undefined;
  onConsumeProfileJump?: () => void;
  onDetailOpenChange?: (open: boolean) => void;
  onClearReturnFocus: () => void;
}) {
  const {
    active,
    effectiveId,
    pendingFocus,
    pendingReturnFocusId,
    rowRefs,
    openProfileRequest,
    onConsumeProfileJump,
    onDetailOpenChange,
    onClearReturnFocus,
  } = args;

  useEffect(() => {
    if (openProfileRequest) onConsumeProfileJump?.();
  }, [openProfileRequest, onConsumeProfileJump]);

  useLayoutEffect(() => {
    onDetailOpenChange?.(effectiveId !== null);
    return () => onDetailOpenChange?.(false);
  }, [effectiveId, onDetailOpenChange]);

  useEffect(() => {
    if (!pendingFocus || effectiveId !== pendingFocus.profileId) return;
    const timer = window.setTimeout(() => {
      focusControlByAriaLabel('curator-profile-editor', pendingFocus.ariaLabel);
    }, 0);
    return () => window.clearTimeout(timer);
  }, [effectiveId, pendingFocus]);

  useEffect(() => {
    if (!pendingReturnFocusId || !active || effectiveId !== null) return;
    restoreTriggerFocus(rowRefs.current[pendingReturnFocusId]);
    onClearReturnFocus();
  }, [active, effectiveId, onClearReturnFocus, pendingReturnFocusId, rowRefs]);
}

interface ProfileSelectionCore {
  selectedId: string | null;
  focusSeq: number;
  advancedForceOpenSeq: number;
  pendingFocus: PendingProfileFocus | null;
  pendingReturnFocusId: string | null;
  actionMode: { mode: 'none' | 'rename' | 'delete'; profileId: string | null; resetGen: number };
}

function initialSelectionCore(
  profiles: Record<string, CuratorProfileSettings>,
  resetGeneration: number,
  request: ProfileJumpRequest | null | undefined,
): ProfileSelectionCore {
  const id = resolveJumpProfileId(profiles, request);
  return {
    selectedId: id,
    focusSeq: id ? 1 : 0,
    advancedForceOpenSeq: id && request?.focusField === 'extraBody' ? 1 : 0,
    pendingFocus: initialPendingFocus(profiles, request),
    pendingReturnFocusId: null,
    actionMode: { mode: 'none', profileId: id, resetGen: resetGeneration },
  };
}

function applyJumpToSelectionCore(
  prev: ProfileSelectionCore,
  profiles: Record<string, CuratorProfileSettings>,
  resetGeneration: number,
  request: ProfileJumpRequest,
): ProfileSelectionCore {
  const nextId = resolveJumpProfileId(profiles, request);
  if (!nextId) return prev;
  return {
    selectedId: nextId,
    focusSeq: prev.focusSeq + 1,
    advancedForceOpenSeq:
      prev.advancedForceOpenSeq + (request.focusField === 'extraBody' ? 1 : 0),
    pendingFocus: initialPendingFocus(profiles, request),
    pendingReturnFocusId: null,
    actionMode: { mode: 'none', profileId: nextId, resetGen: resetGeneration },
  };
}

interface CuratorSelectionArgs {
  active: boolean;
  profiles: Record<string, CuratorProfileSettings>;
  resetGeneration: number;
  returnToMenuSeq: number;
  openProfileRequest: ProfileJumpRequest | null | undefined;
  onConsumeProfileJump?: () => void;
  onCaptureMenuScroll?: () => void;
  onDetailOpenChange?: (open: boolean) => void;
}

function returnSelectionToMenu(
  prev: ProfileSelectionCore,
  resetGeneration: number,
): ProfileSelectionCore {
  if (!prev.selectedId) return prev;
  return {
    ...prev,
    selectedId: null,
    pendingFocus: null,
    pendingReturnFocusId: prev.selectedId,
    actionMode: { mode: 'none', profileId: null, resetGen: resetGeneration },
  };
}

function useCuratorSelectionState(args: CuratorSelectionArgs) {
  const { active, profiles, resetGeneration, returnToMenuSeq, openProfileRequest } = args;
  const [core, setCore] = useState(() =>
    initialSelectionCore(profiles, resetGeneration, openProfileRequest),
  );
  const [consumedJumpSeq, setConsumedJumpSeq] = useState<number | null>(
    openProfileRequest?.seq ?? null,
  );
  const [handledReturnSeq, setHandledReturnSeq] = useState(returnToMenuSeq);
  const rowRefs = useRef<Record<string, HTMLButtonElement | null>>({});

  if (openProfileRequest && openProfileRequest.seq !== consumedJumpSeq) {
    setConsumedJumpSeq(openProfileRequest.seq);
    setCore((prev) => applyJumpToSelectionCore(prev, profiles, resetGeneration, openProfileRequest));
  }
  if (returnToMenuSeq !== handledReturnSeq) {
    setHandledReturnSeq(returnToMenuSeq);
    setCore((prev) => returnSelectionToMenu(prev, resetGeneration));
  }

  const clearReturnFocus = useCallback(
    () =>
      setCore((prev) => (prev.pendingReturnFocusId ? { ...prev, pendingReturnFocusId: null } : prev)),
    [],
  );
  const effectiveId =
    core.selectedId && Object.hasOwn(profiles, core.selectedId) ? core.selectedId : null;
  useProfileFocusEffects({
    active,
    effectiveId,
    pendingFocus: core.pendingFocus,
    pendingReturnFocusId: core.pendingReturnFocusId,
    rowRefs,
    openProfileRequest,
    onConsumeProfileJump: args.onConsumeProfileJump,
    onDetailOpenChange: args.onDetailOpenChange,
    onClearReturnFocus: clearReturnFocus,
  });
  const actionMode =
    core.actionMode.profileId === effectiveId && core.actionMode.resetGen === resetGeneration
      ? core.actionMode.mode
      : 'none';
  const { onCaptureMenuScroll, onDetailOpenChange } = args;
  const closeProfile = useCallback(() => {
    onDetailOpenChange?.(false);
    setCore((prev) => returnSelectionToMenu(prev, resetGeneration));
  }, [onDetailOpenChange, resetGeneration]);
  const openProfile = (id: string) => {
    onCaptureMenuScroll?.();
    onDetailOpenChange?.(true);
    setCore((prev) => ({
      ...prev,
      selectedId: id,
      focusSeq: prev.focusSeq + 1,
      pendingFocus: null,
      pendingReturnFocusId: null,
      actionMode: { mode: 'none', profileId: id, resetGen: resetGeneration },
    }));
  };
  const setSelectedId = (id: string | null) => {
    onDetailOpenChange?.(id !== null);
    setCore((prev) => ({ ...prev, selectedId: id, pendingFocus: null, pendingReturnFocusId: null }));
  };
  const setActionMode = (mode: 'none' | 'rename' | 'delete') =>
    setCore((prev) => ({
      ...prev,
      actionMode: { mode, profileId: effectiveId, resetGen: resetGeneration },
    }));

  return {
    effectiveId,
    actionMode,
    focusSeq: core.focusSeq,
    advancedForceOpenSeq: core.advancedForceOpenSeq,
    rowRefs,
    setSelectedId,
    openProfile,
    closeProfile,
    setActionMode,
  };
}

interface CuratorPipelineSectionProps {
  active?: boolean;
  draft: EditableSettings;
  agents: RoleAgentChoice[];
  operations?: readonly SettingsPatchOperation[];
  extraBodyDrafts: Record<string, LocalFieldDraft>;
  resetGeneration: number;
  disabled: boolean;
  escapeBlocked?: boolean;
  returnToMenuSeq?: number;
  openProfileRequest?: ProfileJumpRequest | null;
  addProfileDraft?: AddProfileDraft;
  onAddProfileDraftChange?: (next: AddProfileDraft) => void;
  onConsumeProfileJump?: () => void;
  onCaptureMenuScroll?: () => void;
  onDetailOpenChange?: (open: boolean) => void;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
  onExtraBodyDraftChange: (profileId: string, next: LocalFieldDraft | null) => void;
  onRenameExtraBodyDraft: (oldId: string, newId: string) => void;
}

export function CuratorPipelineSection(props: CuratorPipelineSectionProps) {
  const { draft, resetGeneration, disabled, onUpdateDraft } = props;
  const profiles = draft.curatorPipeline.profiles ?? {};
  const profileIds = Object.keys(profiles).sort();
  const [localAddDraft, setLocalAddDraft] = useState<AddProfileDraft>(INITIAL_ADD_PROFILE_DRAFT);
  const addDraft = props.addProfileDraft ?? localAddDraft;
  const setAddDraft = props.onAddProfileDraftChange ?? setLocalAddDraft;
  const addInputRef = useRef<HTMLInputElement | null>(null);
  const sel = useCuratorSelectionState({
    active: props.active ?? true,
    profiles,
    resetGeneration,
    returnToMenuSeq: props.returnToMenuSeq ?? 0,
    openProfileRequest: props.openProfileRequest,
    onConsumeProfileJump: props.onConsumeProfileJump,
    onCaptureMenuScroll: props.onCaptureMenuScroll,
    onDetailOpenChange: props.onDetailOpenChange,
  });
  const activeProfile = sel.effectiveId ? profiles[sel.effectiveId] : undefined;
  const handleToggleAdd = () => {
    if (addDraft.open) {
      setAddDraft(INITIAL_ADD_PROFILE_DRAFT);
      return;
    }
    setAddDraft({ ...addDraft, open: true, error: null });
    window.setTimeout(() => addInputRef.current?.focus(), 0);
  };
  const handleAdd = (id: string, kind: CuratorProfileKind) => {
    onUpdateDraft((next) => {
      if (!next.curatorPipeline.profiles) next.curatorPipeline.profiles = {};
      next.curatorPipeline.profiles[id] = createDefaultProfile(kind);
    });
    setAddDraft(INITIAL_ADD_PROFILE_DRAFT);
    sel.openProfile(id);
  };
  if (sel.effectiveId && activeProfile) {
    return (
      <SelectedProfileDetail
        selectedId={sel.effectiveId} activeProfile={activeProfile} profileIds={profileIds}
        draft={draft} agents={props.agents} extraBodyDrafts={props.extraBodyDrafts}
        resetGeneration={resetGeneration} disabled={disabled} escapeBlocked={props.escapeBlocked}
        focusSeq={sel.focusSeq} advancedForceOpenSeq={sel.advancedForceOpenSeq}
        actionMode={sel.actionMode} onSetActionMode={sel.setActionMode}
        onSelectId={sel.setSelectedId} onBack={sel.closeProfile} onUpdateDraft={onUpdateDraft}
        onExtraBodyDraftChange={props.onExtraBodyDraftChange}
        onRenameExtraBodyDraft={props.onRenameExtraBodyDraft}
      />
    );
  }
  return (
    <ProfileRosterColumn
      draft={draft} profileIds={profileIds} addDraft={addDraft} addInputRef={addInputRef}
      operations={props.operations ?? []} extraBodyDrafts={props.extraBodyDrafts}
      disabled={disabled} rowRefs={sel.rowRefs} onToggleAdd={handleToggleAdd}
      onAddDraftChange={setAddDraft} onSelect={sel.openProfile} onAdd={handleAdd}
      onDefaultChange={(nextDefault) =>
        onUpdateDraft((next) => {
          if (nextDefault) next.curatorPipeline.defaultProfile = nextDefault;
          else delete next.curatorPipeline.defaultProfile;
        })
      }
    />
  );
}
