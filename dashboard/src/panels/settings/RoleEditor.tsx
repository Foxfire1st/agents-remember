import { useEffect, useState } from 'react';

import { resolveCatalogChoice, type RoleAgentChoice } from '../../data/paseoCatalog';
import type {
  EditableSettings,
  PreservedExtraArgs,
  RoleRowSettings,
  RoleStepUpSettings,
  SettingsProvenance,
} from '../../data/settingsApi';
import { launcherButton, launcherChip } from '../../grammar/viewTabLook';
import {
  checkExtraArgsConflict,
  effectiveRoleHarness,
  harnessesForRole,
  preservedExtraArgsFor,
  roleMetaFor,
  roleRowHasContent,
  type ExtraArgsConflictCheck,
  type SettingsRoleMeta,
} from './model';
import { ProvenancePanel } from './ProvenancePanel';
import { RoleFields } from './RoleFields';
import {
  bannerBox,
  bannerTitle,
  barGroup,
  chipRow,
  collapsibleBox,
  collapsibleToggle,
  hintText,
  sectionCard,
  sectionHead,
  sectionTitle,
  statusChip,
  switchButton,
} from './styles';
import type { SettingsCatalogSnapshot } from './useSettingsController';
import { useSettingsModelOptions } from './useSettingsModelOptions';

const NO_CONFLICT: ExtraArgsConflictCheck = {
  required: false,
  path: '',
  targetHarness: '',
  flagNames: [],
};

function formatCatalogStamp(catalog: SettingsCatalogSnapshot): string {
  const source = catalog.discovery.source;
  const readAt = catalog.discovery.readAt ? catalog.discovery.readAt.slice(11, 19) : 'never';
  return `Catalog: ${source} · ${readAt}`;
}

function ExtraArgsPrompt({
  conflict,
  confirmed,
  disabled,
  onToggle,
}: {
  conflict: ExtraArgsConflictCheck;
  confirmed: boolean;
  disabled: boolean;
  onToggle: (remove: boolean) => void;
}) {
  if (!conflict.required) return null;
  return (
    <div
      role="alert"
      className={bannerBox({ tone: 'warn' })}
      data-testid={`extra-args-confirm-${conflict.path}`}
    >
      <div>
        <span className={bannerTitle({ tone: 'warn' })}>Claude extraArgs conflict</span>
        <span>
          Preserved flags ({conflict.flagNames.join(', ')}) are incompatible with{' '}
          {conflict.targetHarness}. Confirm removal to switch harness.
        </span>
      </div>
      <label className={barGroup}>
        <input
          type="checkbox"
          disabled={disabled}
          checked={confirmed}
          onChange={(event) => onToggle(event.target.checked)}
        />
        <span>Remove preserved extraArgs</span>
      </label>
    </div>
  );
}

function PreservedExtraArgsChips({
  roleMeta,
  flatFlags,
  levelFlags,
}: {
  roleMeta: SettingsRoleMeta;
  flatFlags: string[];
  levelFlags: string[];
}) {
  if (flatFlags.length === 0 && levelFlags.length === 0) return null;
  return (
    <div className={chipRow} data-testid="settings-preserved-extra-args">
      {flatFlags.length > 0 ? (
        <span className={launcherChip}>Preserved Claude extraArgs: {flatFlags.join(', ')}</span>
      ) : null}
      {levelFlags.length > 0 ? (
        <span className={launcherChip}>
          Level ({roleMeta.effectiveLevel}) extraArgs: {levelFlags.join(', ')}
        </span>
      ) : null}
    </div>
  );
}

function StepUpSection({
  roleMeta,
  stepUp,
  harnesses,
  inheritedHarness,
  modelOptionsPending,
  disabled,
  onChange,
}: {
  roleMeta: SettingsRoleMeta;
  stepUp: RoleStepUpSettings | undefined;
  harnesses: RoleAgentChoice[];
  inheritedHarness: string | undefined;
  modelOptionsPending: boolean;
  disabled: boolean;
  onChange: (next: RoleStepUpSettings | undefined) => void;
}) {
  const [open, setOpen] = useState(Boolean(stepUp));
  useEffect(() => {
    setOpen(Boolean(stepUp));
  }, [roleMeta.id, stepUp]);

  if (!roleMeta.supportsStepUp) return null;
  const enabled = stepUp !== undefined;
  return (
    <div className={collapsibleBox} data-testid="settings-stepup-section">
      <div className={sectionHead}>
        <button
          type="button"
          className={collapsibleToggle}
          aria-expanded={open}
          onClick={() => setOpen((cur) => !cur)}
        >
          <span>Step-Up Alternative {enabled ? '(configured)' : '(none)'}</span>
          <span>{open ? '▾' : '▸'}</span>
        </button>
        <button
          type="button"
          role="switch"
          aria-checked={enabled}
          aria-label={`Enable step-up for ${roleMeta.label}`}
          className={switchButton({ checked: enabled })}
          disabled={disabled}
          onClick={() => {
            if (enabled) {
              onChange(undefined);
            } else {
              onChange({});
              setOpen(true);
            }
          }}
        >
          {enabled ? 'Enabled' : 'Off'}
        </button>
      </div>
      {open && enabled ? (
        <RoleFields
          labelPrefix={`${roleMeta.label} step-up`}
          row={stepUp}
          harnesses={harnesses}
          inheritedHarness={inheritedHarness}
          modelOptionsPending={modelOptionsPending}
          disabled={disabled}
          showAfterTries={roleMeta.supportsAfterTries}
          onChange={(nextRow) => onChange(nextRow as RoleStepUpSettings)}
        />
      ) : null}
    </div>
  );
}

function LevelOverrideBox({
  roleMeta,
  levelRow,
  harnesses,
  inheritedLevelHarness,
  levelPending,
  levelConflict,
  removedExtraArgs,
  disabled,
  onLevelRowChange,
  onToggleRemoveExtraArgs,
}: {
  roleMeta: SettingsRoleMeta;
  levelRow: RoleRowSettings | undefined;
  harnesses: RoleAgentChoice[];
  inheritedLevelHarness: string | undefined;
  levelPending: boolean;
  levelConflict: ExtraArgsConflictCheck;
  removedExtraArgs: ReadonlySet<string>;
  disabled: boolean;
  onLevelRowChange: (next: RoleRowSettings) => void;
  onToggleRemoveExtraArgs: (path: string, remove: boolean) => void;
}) {
  if (!roleMeta.effectiveLevel) return null;
  return (
    <div className={collapsibleBox} data-testid="settings-level-override">
      <h3 className={sectionTitle}>
        Per-Level Override · {roleMeta.effectiveLevel} (orchestration.rolesPerLevel.
        {roleMeta.effectiveLevel}.{roleMeta.id})
      </h3>
      {roleMeta.levelNote ? <span className={hintText}>{roleMeta.levelNote}</span> : null}
      <RoleFields
        labelPrefix={`${roleMeta.label} ${roleMeta.effectiveLevel} override`}
        row={levelRow ?? {}}
        harnesses={harnesses}
        inheritedHarness={inheritedLevelHarness}
        modelOptionsPending={levelPending}
        disabled={disabled}
        onChange={(next) => onLevelRowChange(next as RoleRowSettings)}
      />
      <ExtraArgsPrompt
        conflict={levelConflict}
        confirmed={removedExtraArgs.has(levelConflict.path)}
        disabled={disabled}
        onToggle={(remove) => onToggleRemoveExtraArgs(levelConflict.path, remove)}
      />
    </div>
  );
}

interface AdvancedSectionProps {
  roleMeta: SettingsRoleMeta;
  levelRow: RoleRowSettings | undefined;
  harnesses: RoleAgentChoice[];
  inheritedLevelHarness: string | undefined;
  levelPending: boolean;
  preservedExtraArgs: PreservedExtraArgs;
  levelConflict: ExtraArgsConflictCheck;
  removedExtraArgs: ReadonlySet<string>;
  provenance: SettingsProvenance;
  availableRepos: string[];
  selectedRepo: string | null;
  disabled: boolean;
  onLevelRowChange: (next: RoleRowSettings) => void;
  onToggleRemoveExtraArgs: (path: string, remove: boolean) => void;
  onSelectRepo: (repoId: string | null) => void;
}

function AdvancedSection(props: AdvancedSectionProps) {
  const { roleMeta, levelRow, preservedExtraArgs, levelConflict } = props;
  const flatFlags = preservedExtraArgsFor(preservedExtraArgs, roleMeta.id, null);
  const levelFlags = roleMeta.effectiveLevel
    ? preservedExtraArgsFor(preservedExtraArgs, roleMeta.id, roleMeta.effectiveLevel)
    : [];
  const populated =
    roleRowHasContent(levelRow) ||
    flatFlags.length > 0 ||
    levelFlags.length > 0 ||
    levelConflict.required;
  const [open, setOpen] = useState(populated);
  useEffect(() => {
    setOpen(populated);
  }, [roleMeta.id, populated]);

  return (
    <div className={collapsibleBox} data-testid="settings-advanced-section">
      <button
        type="button"
        className={collapsibleToggle}
        aria-expanded={open}
        onClick={() => setOpen((cur) => !cur)}
      >
        <span>Advanced (Level Override, Preserved ExtraArgs, Provenance)</span>
        <span>{open ? '▾' : '▸'}</span>
      </button>
      {open ? (
        <>
          <PreservedExtraArgsChips roleMeta={roleMeta} flatFlags={flatFlags} levelFlags={levelFlags} />
          <LevelOverrideBox
            roleMeta={roleMeta}
            levelRow={levelRow}
            harnesses={props.harnesses}
            inheritedLevelHarness={props.inheritedLevelHarness}
            levelPending={props.levelPending}
            levelConflict={levelConflict}
            removedExtraArgs={props.removedExtraArgs}
            disabled={props.disabled}
            onLevelRowChange={props.onLevelRowChange}
            onToggleRemoveExtraArgs={props.onToggleRemoveExtraArgs}
          />
          <ProvenancePanel
            roleId={roleMeta.id}
            level={roleMeta.effectiveLevel}
            provenance={props.provenance}
            availableRepos={props.availableRepos}
            selectedRepo={props.selectedRepo}
            onSelectRepo={props.onSelectRepo}
          />
        </>
      ) : null}
    </div>
  );
}

function RoleEditorHeader({
  roleMeta,
  catalog,
  catalogRefreshing,
  onRefreshCatalog,
}: {
  roleMeta: SettingsRoleMeta;
  catalog: SettingsCatalogSnapshot;
  catalogRefreshing: boolean;
  onRefreshCatalog: () => void;
}) {
  return (
    <div className={sectionHead}>
      <h2 className={sectionTitle}>
        {roleMeta.label} ({roleMeta.id})
      </h2>
      <div className={barGroup}>
        <span
          className={statusChip({ tone: catalog.discovery.source === 'fresh' ? 'live' : 'quiet' })}
          data-testid="settings-catalog-freshness"
        >
          {formatCatalogStamp(catalog)}
        </span>
        <button
          type="button"
          className={launcherButton({ selected: false })}
          disabled={catalogRefreshing}
          onClick={onRefreshCatalog}
        >
          {catalogRefreshing ? 'Refreshing…' : 'Refresh catalog'}
        </button>
      </div>
    </div>
  );
}

function modelIdOrDefault(
  explicit: string | undefined,
  harnesses: RoleAgentChoice[],
  agentId: string | undefined,
): string | undefined {
  return explicit || resolveCatalogChoice(harnesses, { agentId }).nativeDefaultModel?.id;
}

interface RoleEditorOptionsInput {
  active: boolean;
  hostOnline: boolean;
  roleMeta: SettingsRoleMeta;
  draft: EditableSettings;
  row: RoleRowSettings;
  levelRow: RoleRowSettings | undefined;
  catalog: SettingsCatalogSnapshot;
  catalogGeneration: number;
}

function useRoleEditorOptions(args: RoleEditorOptionsInput) {
  const { active, hostOnline, roleMeta, draft, row, levelRow, catalog, catalogGeneration } = args;
  const baseHarnesses = harnessesForRole(catalog.agents, draft.harnesses, {
    allowCuratorPipeline: roleMeta.allowsCuratorPipeline,
  });
  const stepUpHarnesses = harnessesForRole(catalog.agents, draft.harnesses, {
    allowCuratorPipeline: false,
  });
  const baseEffHarness = effectiveRoleHarness(draft, roleMeta.id, null);
  const stepEffHarness = row.stepUp?.harness || baseEffHarness;
  const levelEffHarness = roleMeta.effectiveLevel
    ? effectiveRoleHarness(draft, roleMeta.id, roleMeta.effectiveLevel)
    : undefined;
  const baseOptions = useSettingsModelOptions({
    active,
    hostOnline,
    agents: baseHarnesses,
    agentId: baseEffHarness,
    modelId: modelIdOrDefault(row.model, baseHarnesses, baseEffHarness),
    catalogGeneration,
  });
  const stepOptions = useSettingsModelOptions({
    active: active && Boolean(row.stepUp),
    hostOnline,
    agents: stepUpHarnesses,
    agentId: stepEffHarness,
    modelId: modelIdOrDefault(row.stepUp?.model, stepUpHarnesses, stepEffHarness),
    catalogGeneration,
  });
  const levelOptions = useSettingsModelOptions({
    active: active && Boolean(levelRow),
    hostOnline,
    agents: baseHarnesses,
    agentId: levelEffHarness,
    modelId: modelIdOrDefault(levelRow?.model, baseHarnesses, levelEffHarness),
    catalogGeneration,
  });
  return { baseEffHarness, baseOptions, stepOptions, levelOptions };
}

export interface RoleEditorProps {
  active: boolean;
  hostOnline: boolean;
  roleId: string;
  draft: EditableSettings;
  catalog: SettingsCatalogSnapshot;
  catalogGeneration: number;
  catalogRefreshing: boolean;
  preservedExtraArgs: PreservedExtraArgs;
  removedExtraArgs: ReadonlySet<string>;
  provenance: SettingsProvenance;
  availableRepos: string[];
  selectedRepo: string | null;
  disabled: boolean;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
  onToggleRemoveExtraArgs: (path: string, remove: boolean) => void;
  onRefreshCatalog: () => void;
  onSelectRepo: (repoId: string | null) => void;
}

function makeRoleUpdaters(
  roleId: string,
  level: SettingsRoleMeta['effectiveLevel'],
  stepUp: RoleStepUpSettings | undefined,
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void,
) {
  return {
    onBaseChange: (nextRow: RoleRowSettings | RoleStepUpSettings) =>
      onUpdateDraft((next) => {
        next.roles[roleId] = {
          ...(nextRow as RoleRowSettings),
          ...(stepUp ? { stepUp } : {}),
        };
      }),
    onStepUpChange: (nextStep: RoleStepUpSettings | undefined) =>
      onUpdateDraft((next) => {
        const current = next.roles[roleId] ?? {};
        if (nextStep === undefined) delete current.stepUp;
        else current.stepUp = nextStep;
        next.roles[roleId] = current;
      }),
    onLevelChange: (nextRow: RoleRowSettings) => {
      if (!level) return;
      onUpdateDraft((next) => {
        if (!next.rolesPerLevel[level]) next.rolesPerLevel[level] = {};
        next.rolesPerLevel[level][roleId] = nextRow;
      });
    },
  };
}

export function RoleEditor(props: RoleEditorProps) {
  const { roleId, draft, preservedExtraArgs, removedExtraArgs, disabled } = props;
  const roleMeta = roleMetaFor(roleId);
  const row: RoleRowSettings = draft.roles[roleId] ?? {};
  const level = roleMeta.effectiveLevel;
  const levelRow = level ? draft.rolesPerLevel[level]?.[roleId] : undefined;
  const { baseEffHarness, baseOptions, stepOptions, levelOptions } = useRoleEditorOptions({
    active: props.active,
    hostOnline: props.hostOnline,
    roleMeta,
    draft,
    row,
    levelRow,
    catalog: props.catalog,
    catalogGeneration: props.catalogGeneration,
  });
  const updaters = makeRoleUpdaters(roleId, level, row.stepUp, props.onUpdateDraft);
  const flatConflict = checkExtraArgsConflict(draft, preservedExtraArgs, roleId, null);
  const levelConflict = level
    ? checkExtraArgsConflict(draft, preservedExtraArgs, roleId, level)
    : NO_CONFLICT;
  return (
    <section
      className={sectionCard}
      aria-label={`Edit ${roleMeta.label} settings`}
      data-testid="settings-role-editor"
    >
      <RoleEditorHeader
        roleMeta={roleMeta}
        catalog={props.catalog}
        catalogRefreshing={props.catalogRefreshing}
        onRefreshCatalog={props.onRefreshCatalog}
      />
      <RoleFields
        labelPrefix={roleMeta.label}
        row={row}
        harnesses={baseOptions.agents}
        inheritedHarness={draft.spawn.harness}
        modelOptionsPending={baseOptions.pending}
        disabled={disabled}
        onChange={updaters.onBaseChange}
      />
      <ExtraArgsPrompt
        conflict={flatConflict}
        confirmed={removedExtraArgs.has(flatConflict.path)}
        disabled={disabled}
        onToggle={(remove) => props.onToggleRemoveExtraArgs(flatConflict.path, remove)}
      />
      <StepUpSection
        roleMeta={roleMeta}
        stepUp={row.stepUp}
        harnesses={stepOptions.agents}
        inheritedHarness={baseEffHarness}
        modelOptionsPending={stepOptions.pending}
        disabled={disabled}
        onChange={updaters.onStepUpChange}
      />
      <AdvancedSection
        roleMeta={roleMeta}
        levelRow={levelRow}
        harnesses={levelOptions.agents}
        inheritedLevelHarness={baseEffHarness}
        levelPending={levelOptions.pending}
        preservedExtraArgs={preservedExtraArgs}
        levelConflict={levelConflict}
        removedExtraArgs={removedExtraArgs}
        provenance={props.provenance}
        availableRepos={props.availableRepos}
        selectedRepo={props.selectedRepo}
        disabled={disabled}
        onLevelRowChange={updaters.onLevelChange}
        onToggleRemoveExtraArgs={props.onToggleRemoveExtraArgs}
        onSelectRepo={props.onSelectRepo}
      />
    </section>
  );
}
