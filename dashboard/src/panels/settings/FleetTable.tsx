import { useRef, useState, type KeyboardEvent, type RefObject } from 'react';

import { CURATOR_PIPELINE_AGENT_ID, type RoleAgentChoice } from '../../data/paseoCatalog';
import type {
  EditableSettings,
  PreservedExtraArgs,
  RoleRowSettings,
  SettingsPatchOperation,
  SettingsProvenance,
} from '../../data/settingsApi';
import { launcherButton, launcherSelect } from '../../grammar/viewTabLook';
import {
  harnessesForRole,
  isCautionMode,
  isRoleDirty,
  provenanceBadgeLabel,
  SETTINGS_ROLES,
  type SettingsRoleMeta,
} from './model';
import {
  chipRemoveButton,
  compactDefaultsSummary,
  ghostActionButton,
  hairlineGroup,
  harnessChipPill,
  inlineGrowInput,
  modelPrimaryLine,
  modelSubLine,
  modelStackCell,
  stepUpInlineCell,
  stepUpTargetText,
  stepUpTriesText,
} from './secondaryStyles';
import {
  alarmDot,
  amberDot,
  cardBody,
  cardHeaderBar,
  cautionCell,
  chipRow,
  errorText,
  fieldBox,
  fieldLabel,
  fleetRowButton,
  fleetTable,
  inlineInputRow,
  mutedCell,
  sectionCard,
  sectionTitle,
  statusChip,
  tableScroll,
} from './styles';

function formatStepUpCell(role: SettingsRoleMeta, row: RoleRowSettings | undefined): string {
  if (!role.supportsStepUp) return 'n/a';
  const step = row?.stepUp;
  if (!step) return '—';
  const target = step.model || step.harness || 'configured';
  return role.supportsAfterTries && step.afterTries !== undefined
    ? `→ ${target} (${step.afterTries})`
    : `→ ${target}`;
}

function StepUpCell({
  role,
  row,
}: {
  role: SettingsRoleMeta;
  row: RoleRowSettings | undefined;
}) {
  const fullText = formatStepUpCell(role, row);
  if (!role.supportsStepUp || !row?.stepUp) {
    return (
      <span className={mutedCell} title={fullText}>
        {fullText}
      </span>
    );
  }
  const target = row.stepUp.model || row.stepUp.harness || 'configured';
  const showTries = role.supportsAfterTries && row.stepUp.afterTries !== undefined;
  return (
    <span className={stepUpInlineCell} title={fullText}>
      <span className={stepUpTargetText}>{`→ ${target}`}</span>
      {showTries ? <span className={stepUpTriesText}>{`(${row.stepUp.afterTries})`}</span> : null}
    </span>
  );
}

function ModelHarnessCell({
  row,
  spawnHarness,
}: {
  row: RoleRowSettings | undefined;
  spawnHarness: string | undefined;
}) {
  const model = row?.model;
  const harness = row?.harness;
  if (!model && !harness) {
    return (
      <span
        className={mutedCell}
        title={spawnHarness ? `Inherits spawn harness: ${spawnHarness}` : 'Host default'}
      >
        host default
      </span>
    );
  }
  const primary = model || 'default';
  const secondary = harness || (spawnHarness ? `${spawnHarness} (spawn)` : 'host default');
  return (
    <div className={modelStackCell} title={`${primary} · ${secondary}`}>
      <span className={modelPrimaryLine}>{primary}</span>
      <span className={modelSubLine}>{secondary}</span>
    </div>
  );
}

function EffortModeCell({ row }: { row: RoleRowSettings | undefined }) {
  const effort = row?.effort;
  const isPipeline = row?.harness === CURATOR_PIPELINE_AGENT_ID;
  const mode = isPipeline ? undefined : row?.mode;
  if (!effort && !mode) return <span className={mutedCell}>—</span>;
  const parts = [effort, mode].filter(Boolean).join(' · ');
  const caution = isCautionMode(mode);
  return (
    <span
      className={caution ? cautionCell : undefined}
      data-caution={caution ? 'true' : undefined}
      title={parts}
    >
      {parts}
    </span>
  );
}

function nextRoleIndex(key: string, current: number, length: number): number {
  if (key === 'ArrowDown') return (current + 1) % length;
  if (key === 'ArrowUp') return (current - 1 + length) % length;
  if (key === 'Home') return 0;
  if (key === 'End') return length - 1;
  return -1;
}

function FleetRoleRow({
  role,
  row,
  spawnHarness,
  provenance,
  selected,
  dirty,
  hasError,
  buttonRef,
  onSelect,
  onKeyDown,
}: {
  role: SettingsRoleMeta;
  row: RoleRowSettings | undefined;
  spawnHarness: string | undefined;
  provenance: SettingsProvenance;
  selected: boolean;
  dirty: boolean;
  hasError: boolean;
  buttonRef: (el: HTMLButtonElement | null) => void;
  onSelect: () => void;
  onKeyDown: (event: KeyboardEvent<HTMLButtonElement>) => void;
}) {
  const provenanceLabel = provenanceBadgeLabel(provenance, role.id, role.effectiveLevel);
  const showProvenance = provenanceLabel !== 'user';

  return (
    <tr data-selected={selected ? 'true' : 'false'}>
      <td>
        <button
          ref={buttonRef}
          type="button"
          className={fleetRowButton({ selected })}
          aria-pressed={selected}
          data-testid={`fleet-role-row-${role.id}`}
          onClick={onSelect}
          onKeyDown={onKeyDown}
        >
          <span>{role.label}</span>
          {hasError ? (
            <span className={alarmDot} aria-label="validation error">
              ●
            </span>
          ) : dirty ? (
            <span className={amberDot} aria-label="unsaved changes">
              ●
            </span>
          ) : null}
          {showProvenance ? (
            <span
              className={statusChip({ tone: provenanceLabel === 'host + repo' ? 'warn' : 'info' })}
              data-testid={`fleet-provenance-${role.id}`}
            >
              {provenanceLabel === 'repo override'
                ? 'repo'
                : provenanceLabel === 'host profile'
                  ? 'host'
                  : provenanceLabel}
            </span>
          ) : null}
        </button>
      </td>
      <td>
        <ModelHarnessCell row={row} spawnHarness={spawnHarness} />
      </td>
      <td>
        <EffortModeCell row={row} />
      </td>
      <td>
        <StepUpCell role={role} row={row} />
      </td>
    </tr>
  );
}

export function FleetOverviewTable({
  draft,
  provenance,
  operations,
  errorRoles,
  selectedRole,
  rowRefs,
  onSelectRole,
  onTraverseRole,
}: {
  draft: EditableSettings;
  provenance: SettingsProvenance;
  operations: readonly SettingsPatchOperation[];
  errorRoles?: ReadonlySet<string>;
  selectedRole: string;
  rowRefs?: RefObject<Record<string, HTMLButtonElement | null>>;
  onSelectRole: (roleId: string) => void;
  onTraverseRole?: (roleId: string) => void;
}) {
  const localRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const refs = rowRefs ?? localRefs;
  const spawnHarness = draft.spawn.harness;

  const handleRowKeyDown = (event: KeyboardEvent<HTMLButtonElement>, idx: number) => {
    const nextIdx = nextRoleIndex(event.key, idx, SETTINGS_ROLES.length);
    if (nextIdx < 0) return;
    event.preventDefault();
    const nextRole = SETTINGS_ROLES[nextIdx];
    if (onTraverseRole) onTraverseRole(nextRole.id);
    else onSelectRole(nextRole.id);
    refs.current[nextRole.id]?.focus();
  };

  return (
    <section
      className={sectionCard}
      aria-label="Agent Roles Fleet Overview"
      data-testid="settings-fleet-table"
    >
      <div className={cardHeaderBar}>
        <h2 className={sectionTitle}>Agent Roles Fleet</h2>
      </div>
      <div className={tableScroll}>
        <table className={fleetTable}>
          <colgroup>
            <col />
            <col />
            <col />
            <col />
          </colgroup>
          <thead>
            <tr>
              <th scope="col">Role</th>
              <th scope="col">Model &amp; Harness</th>
              <th scope="col">Effort / Mode</th>
              <th scope="col">Step-Up</th>
            </tr>
          </thead>
          <tbody>
            {SETTINGS_ROLES.map((role, idx) => (
              <FleetRoleRow
                key={role.id}
                role={role}
                row={draft.roles[role.id]}
                spawnHarness={spawnHarness}
                provenance={provenance}
                selected={selectedRole === role.id}
                dirty={isRoleDirty(role.id, operations)}
                hasError={Boolean(errorRoles?.has(role.id))}
                buttonRef={(el) => {
                  refs.current[role.id] = el;
                }}
                onSelect={() => onSelectRole(role.id)}
                onKeyDown={(event) => handleRowKeyDown(event, idx)}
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

function CustomHarnessChips({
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
          <span key={id} className={harnessChipPill}>
            <span>{id}</span>
            <button
              type="button"
              className={chipRemoveButton}
              aria-label={`Remove custom harness ${id}`}
              title={
                hasExtraArgs
                  ? `Cannot remove ${id} while preserved extraArgs exist on this harness.`
                  : `Remove custom harness ${id}`
              }
              disabled={disabled || hasExtraArgs}
              onClick={() => onRemove(id)}
            >
              ×
            </button>
          </span>
        );
      })}
    </div>
  );
}

function GlobalDefaultsInlineEditor({
  draft,
  agents,
  disabled,
  addInputRef,
  onUpdateDraft,
}: {
  draft: EditableSettings;
  agents: RoleAgentChoice[];
  disabled: boolean;
  addInputRef: RefObject<HTMLInputElement | null>;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
}) {
  const [newHarness, setNewHarness] = useState('');
  const [harnessError, setHarnessError] = useState<string | null>(null);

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
    <div className={cardBody}>
      <div className={hairlineGroup}>
        <SpawnHarnessPicker
          draft={draft}
          agents={agents}
          disabled={disabled}
          onUpdateDraft={onUpdateDraft}
        />
        <div className={fieldBox}>
          <span className={fieldLabel}>Custom Harness IDs (orchestration.harnesses)</span>
          <div className={inlineInputRow}>
            <input
              ref={addInputRef}
              type="text"
              className={inlineGrowInput}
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
      </div>
    </div>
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
  const [expanded, setExpanded] = useState(false);
  const addInputRef = useRef<HTMLInputElement | null>(null);
  const customIds = Object.keys(draft.harnesses).sort();
  const spawnLabel = draft.spawn.harness || 'Auto-detect';

  const openAndFocusAdd = () => {
    setExpanded(true);
    window.setTimeout(() => addInputRef.current?.focus(), 0);
  };

  return (
    <section
      className={sectionCard}
      aria-label="Global Role Defaults"
      data-testid="settings-global-defaults"
    >
      <div className={cardHeaderBar}>
        <h2 className={sectionTitle}>Global Defaults</h2>
      </div>
      <div className={compactDefaultsSummary}>
        <span>
          <span className={mutedCell}>Spawn: </span>
          <strong>{spawnLabel}</strong>
        </span>
        <CustomHarnessChips
          customIds={customIds}
          preservedExtraArgs={preservedExtraArgs}
          disabled={disabled}
          onRemove={(id) =>
            onUpdateDraft((next) => {
              delete next.harnesses[id];
            })
          }
        />
        <button
          type="button"
          className={ghostActionButton}
          disabled={disabled}
          onClick={openAndFocusAdd}
        >
          + Add
        </button>
        <button
          type="button"
          className={ghostActionButton}
          aria-expanded={expanded}
          data-testid="settings-global-defaults-toggle"
          onClick={() => setExpanded((cur) => !cur)}
        >
          {expanded ? 'Done ▴' : 'Edit ▾'}
        </button>
      </div>
      {expanded ? (
        <GlobalDefaultsInlineEditor
          draft={draft}
          agents={agents}
          disabled={disabled}
          addInputRef={addInputRef}
          onUpdateDraft={onUpdateDraft}
        />
      ) : null}
    </section>
  );
}
