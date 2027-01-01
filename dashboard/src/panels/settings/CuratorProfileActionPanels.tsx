import { useState } from 'react';

import { launcherButton, launcherSelect } from '../../grammar/viewTabLook';
import type { CuratorProfileReference } from './curatorPipelineModel';
import { destructiveButton, inlineGrowInput } from './secondaryStyles';
import {
  bannerBox,
  bannerTitle,
  barGroup,
  errorText,
  fieldBox,
  fieldLabel,
  hintText,
  inlineInputRow,
  provenanceList,
} from './styles';

function ReferenceList({ refs }: { refs: CuratorProfileReference[] }) {
  return (
    <ul className={provenanceList}>
      {refs.map((ref) => (
        <li key={ref.path}>
          <code>{ref.path}</code> ({ref.label})
        </li>
      ))}
    </ul>
  );
}

function RenameRefGuard({
  profileId,
  refs,
  updateRefs,
  disabled,
  onToggle,
}: {
  profileId: string;
  refs: CuratorProfileReference[];
  updateRefs: boolean;
  disabled: boolean;
  onToggle: (checked: boolean) => void;
}) {
  if (refs.length === 0) return null;
  return (
    <div role="alert" data-testid="curator-ref-guard-rename">
      <span className={errorText}>
        Profile &ldquo;{profileId}&rdquo; is referenced in {refs.length}{' '}
        {refs.length === 1 ? 'place' : 'places'}. Update references atomically in this save or
        repoint them first:
      </span>
      <ReferenceList refs={refs} />
      <label className={barGroup}>
        <input
          type="checkbox"
          disabled={disabled}
          checked={updateRefs}
          onChange={(event) => onToggle(event.target.checked)}
        />
        <span>Atomically update all {refs.length} references to the new name</span>
      </label>
    </div>
  );
}

export function RenameProfilePanel({
  profileId,
  existingIds,
  refs,
  disabled,
  onRename,
  onCancel,
}: {
  profileId: string;
  existingIds: readonly string[];
  refs: CuratorProfileReference[];
  disabled: boolean;
  onRename: (nextId: string, updateRefs: boolean) => void;
  onCancel: () => void;
}) {
  const [targetId, setTargetId] = useState(profileId);
  const [updateRefs, setUpdateRefs] = useState(false);
  const trimmed = targetId.trim();
  const duplicate = Boolean(trimmed) && trimmed !== profileId && existingIds.includes(trimmed);
  const submitDisabled =
    disabled || !trimmed || trimmed === profileId || duplicate || (refs.length > 0 && !updateRefs);

  return (
    <div className={bannerBox({ tone: 'warn' })} data-testid="curator-rename-panel">
      <div className={fieldBox}>
        <span className={bannerTitle({ tone: 'warn' })}>
          Rename profile &ldquo;{profileId}&rdquo;
        </span>
        <div className={inlineInputRow}>
          <input
            type="text"
            className={inlineGrowInput}
            aria-label="Renamed profile ID"
            disabled={disabled}
            value={targetId}
            onChange={(event) => setTargetId(event.target.value)}
          />
          <button
            type="button"
            className={launcherButton({ selected: true })}
            disabled={submitDisabled}
            onClick={() => onRename(trimmed, updateRefs)}
          >
            {refs.length > 0 ? 'Rename & update references' : 'Rename profile'}
          </button>
          <button type="button" className={launcherButton({ selected: false })} onClick={onCancel}>
            Cancel
          </button>
        </div>
        {duplicate ? (
          <span role="alert" className={errorText}>
            Profile &ldquo;{trimmed}&rdquo; already exists.
          </span>
        ) : null}
        <RenameRefGuard
          profileId={profileId}
          refs={refs}
          updateRefs={updateRefs}
          disabled={disabled}
          onToggle={setUpdateRefs}
        />
      </div>
    </div>
  );
}

export function DeleteProfilePanel({
  profileId,
  otherIds,
  refs,
  disabled,
  onDelete,
  onCancel,
}: {
  profileId: string;
  otherIds: readonly string[];
  refs: CuratorProfileReference[];
  disabled: boolean;
  onDelete: (replacement: string | null) => void;
  onCancel: () => void;
}) {
  const [resolution, setResolution] = useState<string>(otherIds[0] ?? '__clear__');
  const [confirmedAtomic, setConfirmedAtomic] = useState(false);
  const blockedByRefs = refs.length > 0 && !confirmedAtomic;

  return (
    <div className={bannerBox({ tone: 'alarm' })} data-testid="curator-delete-panel">
      <div className={fieldBox}>
        <span className={bannerTitle({ tone: 'alarm' })}>Delete profile &ldquo;{profileId}&rdquo;</span>
        {refs.length > 0 ? (
          <div role="alert" data-testid="curator-ref-guard-delete">
            <span className={errorText}>
              Cannot delete &ldquo;{profileId}&rdquo; while referenced by {refs.length}{' '}
              {refs.length === 1 ? 'setting' : 'settings'}. Update references first or resolve them
              atomically below:
            </span>
            <ReferenceList refs={refs} />
            <div className={inlineInputRow}>
              <label className={fieldBox}>
                <span className={fieldLabel}>Reference resolution</span>
                <select
                  className={launcherSelect}
                  aria-label="Delete profile reference resolution"
                  disabled={disabled}
                  value={resolution}
                  onChange={(event) => setResolution(event.target.value)}
                >
                  {otherIds.map((id) => (
                    <option key={id} value={id}>
                      Reassign references to {id}
                    </option>
                  ))}
                  <option value="__clear__">Clear referencing fields</option>
                </select>
              </label>
            </div>
            <label className={barGroup}>
              <input
                type="checkbox"
                disabled={disabled}
                checked={confirmedAtomic}
                onChange={(event) => setConfirmedAtomic(event.target.checked)}
              />
              <span>Atomically update references and delete &ldquo;{profileId}&rdquo;</span>
            </label>
          </div>
        ) : (
          <span className={hintText}>No settings reference &ldquo;{profileId}&rdquo;.</span>
        )}
        <div className={barGroup}>
          <button
            type="button"
            className={destructiveButton}
            disabled={disabled || blockedByRefs}
            onClick={() => onDelete(resolution === '__clear__' ? null : resolution)}
          >
            {refs.length > 0 ? 'Delete & update references' : 'Confirm delete'}
          </button>
          <button type="button" className={launcherButton({ selected: false })} onClick={onCancel}>
            Cancel
          </button>
        </div>
      </div>
    </div>
  );
}
