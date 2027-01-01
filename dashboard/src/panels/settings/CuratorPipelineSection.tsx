import { useState } from 'react';

import type { RoleAgentChoice } from '../../data/paseoCatalog';
import type {
  CuratorProfileKind,
  CuratorProfileSettings,
  EditableSettings,
} from '../../data/settingsApi';
import { launcherButton, launcherSelect } from '../../grammar/viewTabLook';
import {
  createDefaultProfile,
  deleteProfileInDraft,
  findCuratorProfileReferences,
  renameProfileInDraft,
  type CuratorProfileReference,
  type LocalFieldDraft,
} from './curatorPipelineModel';
import { DeleteProfilePanel, RenameProfilePanel } from './CuratorProfileActionPanels';
import { CuratorProfileFields } from './CuratorProfileFields';
import {
  destructiveButton,
  inlineGrowInput,
  profileListBox,
  profileRow,
  profileSelectButton,
} from './secondaryStyles';
import {
  barGroup,
  chipRow,
  errorText,
  fieldBox,
  fieldLabel,
  hintText,
  inlineInputRow,
  sectionCard,
  sectionHead,
  sectionTitle,
  statusChip,
} from './styles';

function DefaultProfilePicker({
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
    <label className={fieldBox}>
      <span className={fieldLabel}>Default Profile · curatorPipeline.defaultProfile</span>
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
    </label>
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
    <div className={fieldBox}>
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
  refCount,
  onSelect,
}: {
  id: string;
  entry: CuratorProfileSettings;
  selected: boolean;
  isDefault: boolean;
  refCount: number;
  onSelect: () => void;
}) {
  return (
    <div className={profileRow} data-selected={selected ? 'true' : 'false'}>
      <button
        type="button"
        className={profileSelectButton}
        aria-pressed={selected}
        data-testid={`curator-profile-select-${id}`}
        onClick={onSelect}
      >
        {id}
      </button>
      <div className={chipRow}>
        <span className={statusChip({ tone: 'info' })}>{entry.kind}</span>
        <span className={hintText}>{profileSummaryLabel(entry)}</span>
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

function ProfileListCard({
  draft,
  profileIds,
  selectedId,
  disabled,
  onSelect,
  onAdd,
  onDefaultChange,
}: {
  draft: EditableSettings;
  profileIds: string[];
  selectedId: string | null;
  disabled: boolean;
  onSelect: (id: string) => void;
  onAdd: (id: string, kind: CuratorProfileKind) => void;
  onDefaultChange: (next: string | undefined) => void;
}) {
  const profiles = draft.curatorPipeline.profiles ?? {};
  return (
    <section
      className={sectionCard}
      aria-label="Curator Pipeline Profiles"
      data-testid="settings-curator-pipeline-section"
    >
      <div className={sectionHead}>
        <h2 className={sectionTitle}>Curator Pipeline · orchestration.curatorPipeline</h2>
        <span className={statusChip({ tone: 'quiet' })}>
          {profileIds.length} {profileIds.length === 1 ? 'profile' : 'profiles'}
        </span>
      </div>
      <DefaultProfilePicker
        defaultProfile={draft.curatorPipeline.defaultProfile}
        profileIds={profileIds}
        disabled={disabled}
        onChange={onDefaultChange}
      />
      <AddProfileBar existingIds={profileIds} disabled={disabled} onAdd={onAdd} />
      {profileIds.length === 0 ? (
        <span className={hintText}>
          No Curator Pipeline profiles configured yet. Add an openai_compatible or host_seat profile
          above.
        </span>
      ) : (
        <div className={profileListBox} data-testid="curator-profiles-list">
          {profileIds.map((id) => (
            <ProfileListRow
              key={id}
              id={id}
              entry={profiles[id]}
              selected={selectedId === id}
              isDefault={draft.curatorPipeline.defaultProfile === id}
              refCount={findCuratorProfileReferences(draft, id).length}
              onSelect={() => onSelect(id)}
            />
          ))}
        </div>
      )}
    </section>
  );
}

function ProfileEditorToolbar({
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
    <div className={sectionHead}>
      <h3 className={sectionTitle}>Profile · {selectedId}</h3>
      <div className={barGroup}>
        <select
          className={launcherSelect}
          aria-label="Edit profile kind"
          disabled={disabled}
          value={kind}
          onChange={(event) => onKindChange(event.target.value as CuratorProfileKind)}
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
    <section
      className={sectionCard}
      aria-label={`Edit Curator profile ${selectedId}`}
      data-testid="curator-profile-editor"
    >
      <ProfileEditorToolbar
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
    </section>
  );
}

interface CuratorPipelineSectionProps {
  draft: EditableSettings;
  agents: RoleAgentChoice[];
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
  const [selectedId, setSelectedId] = useState<string | null>(() => profileIds[0] ?? null);
  const [drawerState, setDrawerState] = useState<{
    mode: 'none' | 'rename' | 'delete';
    profileId: string | null;
    resetGen: number;
  }>({ mode: 'none', profileId: null, resetGen: resetGeneration });
  const effectiveId =
    selectedId && Object.hasOwn(profiles, selectedId) ? selectedId : (profileIds[0] ?? null);
  const activeProfile = effectiveId ? profiles[effectiveId] : undefined;
  const actionMode =
    drawerState.profileId === effectiveId && drawerState.resetGen === resetGeneration
      ? drawerState.mode
      : 'none';
  const setActionMode = (mode: 'none' | 'rename' | 'delete') => {
    setDrawerState({ mode, profileId: effectiveId, resetGen: resetGeneration });
  };

  const handleAdd = (id: string, kind: CuratorProfileKind) => {
    onUpdateDraft((next) => {
      if (!next.curatorPipeline.profiles) next.curatorPipeline.profiles = {};
      next.curatorPipeline.profiles[id] = createDefaultProfile(kind);
    });
    setSelectedId(id);
    setDrawerState({ mode: 'none', profileId: id, resetGen: resetGeneration });
  };

  return (
    <>
      <ProfileListCard
        draft={draft}
        profileIds={profileIds}
        selectedId={effectiveId}
        disabled={disabled}
        onSelect={(id) => {
          setSelectedId(id);
          setDrawerState({ mode: 'none', profileId: id, resetGen: resetGeneration });
        }}
        onAdd={handleAdd}
        onDefaultChange={(nextDefault) =>
          onUpdateDraft((next) => {
            if (nextDefault) next.curatorPipeline.defaultProfile = nextDefault;
            else delete next.curatorPipeline.defaultProfile;
          })
        }
      />
      {effectiveId && activeProfile ? (
        <SelectedProfileEditor
          selectedId={effectiveId}
          activeProfile={activeProfile}
          profileIds={profileIds}
          draft={draft}
          agents={props.agents}
          extraBodyDrafts={props.extraBodyDrafts}
          resetGeneration={resetGeneration}
          disabled={disabled}
          actionMode={actionMode}
          onSetActionMode={setActionMode}
          onSelectId={setSelectedId}
          onUpdateDraft={onUpdateDraft}
          onExtraBodyDraftChange={props.onExtraBodyDraftChange}
          onRenameExtraBodyDraft={props.onRenameExtraBodyDraft}
        />
      ) : null}
    </>
  );
}
