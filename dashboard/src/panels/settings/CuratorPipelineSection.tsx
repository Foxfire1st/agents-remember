import { useState } from 'react';

import type { RoleAgentChoice } from '../../data/paseoCatalog';
import type {
  CuratorProfileKind,
  CuratorProfileSettings,
  EditableSettings,
  SettingsPatchOperation,
} from '../../data/settingsApi';
import { launcherButton, launcherSelect } from '../../grammar/viewTabLook';
import {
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
  compactDefaultsSummary,
  curatorSplitGrid,
  destructiveButton,
  hairlineGroup,
  inlineGrowInput,
  inspectorHeading,
  inspectorIdentityBar,
  modelSubLine,
  profileListBox,
  profileRow,
  profileSelectButton,
} from './secondaryStyles';
import {
  alarmDot,
  amberDot,
  barGroup,
  cardBody,
  cardHeaderBar,
  chipRow,
  errorText,
  fieldBox,
  fieldLabel,
  hintText,
  inlineInputRow,
  paneScrollColumn,
  sectionCard,
  sectionTitle,
  statusChip,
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
    <section className={sectionCard} aria-label="Default Curator Profile">
      <div className={cardHeaderBar}>
        <h2 className={sectionTitle}>Default Profile</h2>
      </div>
      <div className={compactDefaultsSummary}>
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
    </section>
  );
}

function AddProfileBar({
  existingIds,
  disabled,
  onAdd,
}: {
  existingIds: readonly string[];
  disabled: boolean;
  onAdd: (id: string, kind: CuratorProfileKind) => void;
}) {
  const [newId, setNewId] = useState('');
  const [newKind, setNewKind] = useState<CuratorProfileKind>('openai_compatible');
  const [error, setError] = useState<string | null>(null);

  const submit = () => {
    const trimmed = newId.trim();
    if (!trimmed) {
      setError('Profile ID cannot be empty.');
      return;
    }
    if (existingIds.includes(trimmed)) {
      setError(`Profile "${trimmed}" already exists.`);
      return;
    }
    setError(null);
    setNewId('');
    onAdd(trimmed, newKind);
  };

  return (
    <div className={cardBody}>
      <div className={hairlineGroup}>
        <span className={fieldLabel}>Add Curator Profile</span>
        <div className={inlineInputRow}>
          <input
            type="text"
            className={inlineGrowInput}
            aria-label="New curator profile ID"
            placeholder="local-qwen"
            disabled={disabled}
            value={newId}
            onChange={(event) => {
              setNewId(event.target.value);
              setError(null);
            }}
          />
          <select
            className={launcherSelect}
            aria-label="New curator profile kind"
            disabled={disabled}
            value={newKind}
            onChange={(event) => setNewKind(event.target.value as CuratorProfileKind)}
            style={{ width: 'auto' }}
          >
            <option value="openai_compatible">openai_compatible</option>
            <option value="host_seat">host_seat</option>
          </select>
          <button
            type="button"
            className={launcherButton({ selected: false })}
            disabled={disabled || !newId.trim()}
            onClick={submit}
          >
            Add profile
          </button>
        </div>
        {error ? (
          <span role="alert" className={errorText}>
            {error}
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
  selected,
  isDefault,
  dirty,
  hasError,
  refCount,
  onSelect,
}: {
  id: string;
  entry: CuratorProfileSettings;
  selected: boolean;
  isDefault: boolean;
  dirty: boolean;
  hasError: boolean;
  refCount: number;
  onSelect: () => void;
}) {
  return (
    <div className={profileRow} data-selected={selected ? 'true' : 'false'}>
      <div className={fieldBox} style={{ gap: '0.12rem' }}>
        <button
          type="button"
          className={profileSelectButton}
          aria-pressed={selected}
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
        {refCount > 0 ? (
          <span className={statusChip({ tone: 'warn' })}>
            {refCount} {refCount === 1 ? 'ref' : 'refs'}
          </span>
        ) : null}
      </div>
    </div>
  );
}

function ProfileRosterPane({
  draft,
  profileIds,
  selectedId,
  operations,
  extraBodyDrafts,
  disabled,
  onSelect,
  onAdd,
  onDefaultChange,
}: {
  draft: EditableSettings;
  profileIds: string[];
  selectedId: string | null;
  operations: readonly SettingsPatchOperation[];
  extraBodyDrafts: Record<string, LocalFieldDraft>;
  disabled: boolean;
  onSelect: (id: string) => void;
  onAdd: (id: string, kind: CuratorProfileKind) => void;
  onDefaultChange: (next: string | undefined) => void;
}) {
  const profiles = draft.curatorPipeline.profiles ?? {};
  return (
    <div className={paneScrollColumn} data-testid="settings-curator-pipeline-section">
      <DefaultProfileBar
        defaultProfile={draft.curatorPipeline.defaultProfile}
        profileIds={profileIds}
        disabled={disabled}
        onChange={onDefaultChange}
      />
      <section className={sectionCard} aria-label="Curator Pipeline Profiles">
        <div className={cardHeaderBar}>
          <h2 className={sectionTitle}>Profile Roster</h2>
          <span className={statusChip({ tone: 'quiet' })}>
            {profileIds.length} {profileIds.length === 1 ? 'profile' : 'profiles'}
          </span>
        </div>
        {profileIds.length === 0 ? (
          <div className={cardBody}>
            <span className={hintText}>
              No Curator Pipeline profiles configured yet. Add an openai_compatible or host_seat
              profile below.
            </span>
          </div>
        ) : (
          <div className={profileListBox} data-testid="curator-profiles-list">
            {profileIds.map((id) => {
              const entry = profiles[id];
              const hasError =
                Object.hasOwn(extraBodyDrafts, id) ||
                (entry.kind === 'openai_compatible' &&
                  Boolean(entry.apiKeyEnv) &&
                  !isValidEnvVarName(entry.apiKeyEnv ?? ''));
              return (
                <ProfileListRow
                  key={id}
                  id={id}
                  entry={entry}
                  selected={selectedId === id}
                  isDefault={draft.curatorPipeline.defaultProfile === id}
                  dirty={isProfileDirty(id, operations)}
                  hasError={hasError}
                  refCount={findCuratorProfileReferences(draft, id).length}
                  onSelect={() => onSelect(id)}
                />
              );
            })}
          </div>
        )}
        <AddProfileBar existingIds={profileIds} disabled={disabled} onAdd={onAdd} />
      </section>
    </div>
  );
}

interface SelectedProfileEditorProps {
  selectedId: string;
  activeProfile: CuratorProfileSettings;
  profileIds: string[];
  draft: EditableSettings;
  agents: RoleAgentChoice[];
  extraBodyDrafts: Record<string, LocalFieldDraft>;
  resetGeneration: number;
  disabled: boolean;
  actionMode: 'none' | 'rename' | 'delete';
  onSetActionMode: (mode: 'none' | 'rename' | 'delete') => void;
  onSelectId: (id: string) => void;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
  onExtraBodyDraftChange: (profileId: string, next: LocalFieldDraft | null) => void;
  onRenameExtraBodyDraft: (oldId: string, newId: string) => void;
}

function ProfileActionDrawer({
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
}: Omit<SelectedProfileEditorProps, 'activeProfile' | 'draft' | 'agents' | 'extraBodyDrafts'> & {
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
          onSetActionMode('none');
        }}
        onCancel={() => onSetActionMode('none')}
      />
    );
  }
  return null;
}

function ProfileInspectorIdentity({
  selectedId,
  kind,
  actionMode,
  disabled,
  onKindChange,
  onSetActionMode,
}: {
  selectedId: string;
  kind: CuratorProfileKind;
  actionMode: 'none' | 'rename' | 'delete';
  disabled: boolean;
  onKindChange: (kind: CuratorProfileKind) => void;
  onSetActionMode: (mode: 'none' | 'rename' | 'delete') => void;
}) {
  return (
    <div className={inspectorIdentityBar}>
      <h3 className={inspectorHeading}>{selectedId}</h3>
      <div className={barGroup}>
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
      </div>
    </div>
  );
}

function SelectedProfileEditor(props: SelectedProfileEditorProps) {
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
    <div className={paneScrollColumn}>
      <section
        className={sectionCard}
        aria-label={`Edit Curator profile ${selectedId}`}
        data-testid="curator-profile-editor"
      >
        <div className={cardHeaderBar}>
          <span className={sectionTitle}>Profile Inspector</span>
          <span className={statusChip({ tone: 'info' })}>{activeProfile.kind}</span>
        </div>
        <div className={cardBody}>
          <ProfileInspectorIdentity
            selectedId={selectedId}
            kind={activeProfile.kind}
            actionMode={props.actionMode}
            disabled={disabled}
            onKindChange={handleKindChange}
            onSetActionMode={props.onSetActionMode}
          />
          <ProfileActionDrawer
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
            disabled={disabled}
            onChange={(nextProfile) =>
              onUpdateDraft((next) => {
                if (!next.curatorPipeline.profiles) next.curatorPipeline.profiles = {};
                next.curatorPipeline.profiles[selectedId] = nextProfile;
              })
            }
            onExtraBodyDraftChange={onExtraBodyDraftChange}
          />
        </div>
      </section>
    </div>
  );
}

function EmptyProfileInspector() {
  return (
    <div className={paneScrollColumn}>
      <section className={sectionCard}>
        <div className={cardHeaderBar}>
          <span className={sectionTitle}>Profile Inspector</span>
        </div>
        <div className={cardBody}>
          <span className={hintText}>Select or add a Curator profile to edit its configuration.</span>
        </div>
      </section>
    </div>
  );
}

function useCuratorSelectionState(
  profiles: Record<string, CuratorProfileSettings>,
  profileIds: string[],
  resetGeneration: number,
) {
  const [selectedId, setSelectedId] = useState<string | null>(() => profileIds[0] ?? null);
  const [drawerState, setDrawerState] = useState<{
    mode: 'none' | 'rename' | 'delete';
    profileId: string | null;
    resetGen: number;
  }>({ mode: 'none', profileId: null, resetGen: resetGeneration });
  const effectiveId =
    selectedId && Object.hasOwn(profiles, selectedId) ? selectedId : (profileIds[0] ?? null);
  const actionMode =
    drawerState.profileId === effectiveId && drawerState.resetGen === resetGeneration
      ? drawerState.mode
      : 'none';
  const selectProfile = (id: string) => {
    setSelectedId(id);
    setDrawerState({ mode: 'none', profileId: id, resetGen: resetGeneration });
  };
  const setActionMode = (mode: 'none' | 'rename' | 'delete') => {
    setDrawerState({ mode, profileId: effectiveId, resetGen: resetGeneration });
  };
  return { effectiveId, actionMode, setSelectedId, selectProfile, setActionMode };
}

interface CuratorPipelineSectionProps {
  draft: EditableSettings;
  agents: RoleAgentChoice[];
  operations?: readonly SettingsPatchOperation[];
  extraBodyDrafts: Record<string, LocalFieldDraft>;
  resetGeneration: number;
  disabled: boolean;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
  onExtraBodyDraftChange: (profileId: string, next: LocalFieldDraft | null) => void;
  onRenameExtraBodyDraft: (oldId: string, newId: string) => void;
}

export function CuratorPipelineSection(props: CuratorPipelineSectionProps) {
  const { draft, resetGeneration, disabled, onUpdateDraft } = props;
  const profiles = draft.curatorPipeline.profiles ?? {};
  const profileIds = Object.keys(profiles).sort();
  const sel = useCuratorSelectionState(profiles, profileIds, resetGeneration);
  const activeProfile = sel.effectiveId ? profiles[sel.effectiveId] : undefined;

  const handleAdd = (id: string, kind: CuratorProfileKind) => {
    onUpdateDraft((next) => {
      if (!next.curatorPipeline.profiles) next.curatorPipeline.profiles = {};
      next.curatorPipeline.profiles[id] = createDefaultProfile(kind);
    });
    sel.selectProfile(id);
  };

  return (
    <div className={curatorSplitGrid} data-testid="settings-curator-split">
      <ProfileRosterPane
        draft={draft}
        profileIds={profileIds}
        selectedId={sel.effectiveId}
        operations={props.operations ?? []}
        extraBodyDrafts={props.extraBodyDrafts}
        disabled={disabled}
        onSelect={sel.selectProfile}
        onAdd={handleAdd}
        onDefaultChange={(nextDefault) =>
          onUpdateDraft((next) => {
            if (nextDefault) next.curatorPipeline.defaultProfile = nextDefault;
            else delete next.curatorPipeline.defaultProfile;
          })
        }
      />
      {sel.effectiveId && activeProfile ? (
        <SelectedProfileEditor
          selectedId={sel.effectiveId}
          activeProfile={activeProfile}
          profileIds={profileIds}
          draft={draft}
          agents={props.agents}
          extraBodyDrafts={props.extraBodyDrafts}
          resetGeneration={resetGeneration}
          disabled={disabled}
          actionMode={sel.actionMode}
          onSetActionMode={sel.setActionMode}
          onSelectId={sel.setSelectedId}
          onUpdateDraft={onUpdateDraft}
          onExtraBodyDraftChange={props.onExtraBodyDraftChange}
          onRenameExtraBodyDraft={props.onRenameExtraBodyDraft}
        />
      ) : (
        <EmptyProfileInspector />
      )}
    </div>
  );
}
