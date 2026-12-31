import { useState } from 'react';

import { CURATOR_PIPELINE_AGENT_ID, type RoleAgentChoice } from '../../data/paseoCatalog';
import type {
  EditableSettings,
  PreservedExtraArgs,
  RoleRowSettings,
  SettingsPatchOperation,
  SettingsProvenance,
} from '../../data/settingsApi';
import { launcherButton, launcherChip, launcherSelect } from '../../grammar/viewTabLook';
import {
  harnessesForRole,
  provenanceBadgeLabel,
  SETTINGS_ROLES,
  type SettingsRoleMeta,
} from './model';
import {
  amberDot,
  chipRow,
  errorText,
  fieldBox,
  fieldLabel,
  fleetRowButton,
  fleetTable,
  inlineInputRow,
  mutedCell,
  sectionCard,
  sectionHead,
  sectionTitle,
  statusChip,
  tableScroll,
  textInput,
} from './styles';

function formatStepUpCell(role: SettingsRoleMeta, row: RoleRowSettings | undefined): string {
  if (!role.supportsStepUp) return 'n/a';
  const step = row?.stepUp;
  if (!step) return '—';
  const target = step.model || step.harness || 'configured';
  return role.supportsAfterTries && step.afterTries ? `${target} (after ${step.afterTries})` : target;
}

function isRoleDirty(roleId: string, operations: readonly SettingsPatchOperation[]): boolean {
  return operations.some(
    (op) =>
      (op.path[1] === 'roles' && op.path[2] === roleId) ||
      (op.path[1] === 'rolesPerLevel' && op.path[3] === roleId),
  );
}

function HarnessCell({
  row,
  spawnHarness,
}: {
  row: RoleRowSettings | undefined;
  spawnHarness: string | undefined;
}) {
  if (row?.harness) return <span>{row.harness}</span>;
  if (spawnHarness) return <span className={mutedCell}>{spawnHarness} (spawn)</span>;
  return <span className={mutedCell}>host default</span>;
}

function ModeCell({ row }: { row: RoleRowSettings | undefined }) {
  if (row?.harness === CURATOR_PIPELINE_AGENT_ID) return <span className={mutedCell}>n/a</span>;
  if (row?.mode) return <span>{row.mode}</span>;
  return <span className={mutedCell}>—</span>;
}

function ProvenanceCell({
  provenance,
  role,
}: {
  provenance: SettingsProvenance;
  role: SettingsRoleMeta;
}) {
  const label = provenanceBadgeLabel(provenance, role.id, role.effectiveLevel);
  const tone = label === 'user' ? 'quiet' : label === 'host + repo' ? 'warn' : 'info';
  return <span className={statusChip({ tone })}>{label}</span>;
}

function FleetRoleRow({
  role,
  row,
  spawnHarness,
  provenance,
  selected,
  dirty,
  onSelect,
}: {
  role: SettingsRoleMeta;
  row: RoleRowSettings | undefined;
  spawnHarness: string | undefined;
  provenance: SettingsProvenance;
  selected: boolean;
  dirty: boolean;
  onSelect: () => void;
}) {
  return (
    <tr data-selected={selected ? 'true' : 'false'}>
      <td>
        <button
          type="button"
          className={fleetRowButton({ selected })}
          aria-pressed={selected}
          data-testid={`fleet-role-row-${role.id}`}
          onClick={onSelect}
        >
          <span>{role.label}</span>
          {dirty ? (
            <span className={amberDot} aria-label="unsaved changes">
              ●
            </span>
          ) : null}
        </button>
      </td>
      <td>
        <HarnessCell row={row} spawnHarness={spawnHarness} />
      </td>
      <td>{row?.model ?? <span className={mutedCell}>default</span>}</td>
      <td>{row?.effort ?? <span className={mutedCell}>—</span>}</td>
      <td>
        <ModeCell row={row} />
      </td>
      <td>{formatStepUpCell(role, row)}</td>
      <td>
        <ProvenanceCell provenance={provenance} role={role} />
      </td>
    </tr>
  );
}

export function FleetOverviewTable({
  draft,
  provenance,
  operations,
  selectedRole,
  onSelectRole,
}: {
  draft: EditableSettings;
  provenance: SettingsProvenance;
  operations: readonly SettingsPatchOperation[];
  selectedRole: string;
  onSelectRole: (roleId: string) => void;
}) {
  const spawnHarness = draft.spawn.harness;
  return (
    <section
      className={sectionCard}
      aria-label="Agent Roles Fleet Overview"
      data-testid="settings-fleet-table"
    >
      <div className={sectionHead}>
        <h2 className={sectionTitle}>Agent Roles Fleet</h2>
        <span className={mutedCell}>Click any role to edit its choices</span>
      </div>
      <div className={tableScroll}>
        <table className={fleetTable}>
          <thead>
            <tr>
              <th scope="col">Role</th>
              <th scope="col">Harness</th>
              <th scope="col">Model</th>
              <th scope="col">Effort</th>
              <th scope="col">Mode</th>
              <th scope="col">Step-Up</th>
              <th scope="col">Provenance</th>
            </tr>
          </thead>
          <tbody>
            {SETTINGS_ROLES.map((role) => (
              <FleetRoleRow
                key={role.id}
                role={role}
                row={draft.roles[role.id]}
                spawnHarness={spawnHarness}
                provenance={provenance}
                selected={selectedRole === role.id}
                dirty={isRoleDirty(role.id, operations)}
                onSelect={() => onSelectRole(role.id)}
              />
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function SpawnHarnessPicker({
  draft,
  agents,
  disabled,
  onUpdateDraft,
}: {
  draft: EditableSettings;
  agents: RoleAgentChoice[];
  disabled: boolean;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
}) {
  const spawnChoices = harnessesForRole(agents, draft.harnesses, { allowCuratorPipeline: false });
  const currentSpawn = draft.spawn.harness ?? '';
  const spawnUnlisted =
    Boolean(currentSpawn) &&
    !spawnChoices.some((agent) => agent.id.toLowerCase() === currentSpawn.toLowerCase());
  return (
    <label className={fieldBox}>
      <span className={fieldLabel}>Default Spawn Harness</span>
      <select
        className={launcherSelect}
        aria-label="Default spawn harness"
        disabled={disabled}
        value={currentSpawn}
        onChange={(event) => {
          const value = event.target.value;
          onUpdateDraft((next) => {
            if (value) next.spawn.harness = value;
            else delete next.spawn.harness;
          });
        }}
      >
        <option value="">Auto-detect (unset)</option>
        {spawnChoices.map((agent) => (
          <option key={agent.id} value={agent.id}>
            {agent.label}
          </option>
        ))}
        {spawnUnlisted ? (
          <option value={currentSpawn}>{currentSpawn} · no longer listed</option>
        ) : null}
      </select>
    </label>
  );
}

function CustomHarnessChipList({
  customIds,
  preservedExtraArgs,
  disabled,
  onRemove,
}: {
  customIds: string[];
  preservedExtraArgs: PreservedExtraArgs;
  disabled: boolean;
  onRemove: (id: string) => void;
}) {
  if (customIds.length === 0) return null;
  return (
    <div className={chipRow} data-testid="custom-harnesses-list">
      {customIds.map((id) => {
        const hasExtraArgs = (preservedExtraArgs.harnesses[id]?.length ?? 0) > 0;
        return (
          <span key={id} className={chipRow}>
            <span className={launcherChip}>{id}</span>
            <button
              type="button"
              className={launcherButton({ selected: false })}
              aria-label={`Remove custom harness ${id}`}
              title={
                hasExtraArgs
                  ? `Cannot remove ${id} while preserved extraArgs exist on this harness.`
                  : `Remove custom harness ${id}`
              }
              disabled={disabled || hasExtraArgs}
              onClick={() => onRemove(id)}
            >
              Remove
            </button>
          </span>
        );
      })}
    </div>
  );
}

function CustomHarnessesEditor({
  draft,
  preservedExtraArgs,
  disabled,
  onUpdateDraft,
}: {
  draft: EditableSettings;
  preservedExtraArgs: PreservedExtraArgs;
  disabled: boolean;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
}) {
  const [newHarness, setNewHarness] = useState('');
  const [harnessError, setHarnessError] = useState<string | null>(null);
  const customIds = Object.keys(draft.harnesses).sort();

  const addCustomHarness = () => {
    const trimmed = newHarness.trim();
    if (!trimmed) return;
    if (trimmed === CURATOR_PIPELINE_AGENT_ID) {
      setHarnessError('curator-pipeline cannot be registered in orchestration.harnesses.');
      return;
    }
    if (trimmed in draft.harnesses) {
      setHarnessError(`Harness "${trimmed}" is already registered.`);
      return;
    }
    setHarnessError(null);
    setNewHarness('');
    onUpdateDraft((next) => {
      next.harnesses[trimmed] = {};
    });
  };

  return (
    <>
      <div className={fieldBox}>
        <span className={fieldLabel}>Custom Harness IDs (orchestration.harnesses)</span>
        <div className={inlineInputRow}>
          <input
            type="text"
            className={textInput}
            aria-label="New custom harness ID"
            placeholder="custom-harness-id"
            disabled={disabled}
            value={newHarness}
            onChange={(event) => {
              setNewHarness(event.target.value);
              setHarnessError(null);
            }}
          />
          <button
            type="button"
            className={launcherButton({ selected: false })}
            disabled={disabled || !newHarness.trim()}
            onClick={addCustomHarness}
          >
            Add harness
          </button>
        </div>
        {harnessError ? (
          <span role="alert" className={errorText}>
            {harnessError}
          </span>
        ) : null}
      </div>
      <CustomHarnessChipList
        customIds={customIds}
        preservedExtraArgs={preservedExtraArgs}
        disabled={disabled}
        onRemove={(id) =>
          onUpdateDraft((next) => {
            delete next.harnesses[id];
          })
        }
      />
    </>
  );
}

export function GlobalRoleDefaultsStrip({
  draft,
  agents,
  preservedExtraArgs,
  disabled,
  onUpdateDraft,
}: {
  draft: EditableSettings;
  agents: RoleAgentChoice[];
  preservedExtraArgs: PreservedExtraArgs;
  disabled: boolean;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
}) {
  return (
    <section
      className={sectionCard}
      aria-label="Global Role Defaults"
      data-testid="settings-global-defaults"
    >
      <div className={sectionHead}>
        <h2 className={sectionTitle}>Global Role Defaults</h2>
      </div>
      <div className={inlineInputRow}>
        <SpawnHarnessPicker
          draft={draft}
          agents={agents}
          disabled={disabled}
          onUpdateDraft={onUpdateDraft}
        />
      </div>
      <CustomHarnessesEditor
        draft={draft}
        preservedExtraArgs={preservedExtraArgs}
        disabled={disabled}
        onUpdateDraft={onUpdateDraft}
      />
    </section>
  );
}
