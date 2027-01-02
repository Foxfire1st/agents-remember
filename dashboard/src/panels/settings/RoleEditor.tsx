import { useEffect } from 'react';

import {
  CURATOR_PIPELINE_AGENT_ID,
  resolveCatalogChoice,
  type RoleAgentChoice,
} from '../../data/paseoCatalog';
import type {
  EditableSettings,
  PreservedExtraArgs,
  RoleRowSettings,
  RoleStepUpSettings,
  SettingsProvenance,
} from '../../data/settingsApi';
import { launcherChip } from '../../grammar/viewTabLook';
import {
  DetailSubpage,
  focusControlByAriaLabel,
  useErrorAwareDisclosure,
} from './DetailSubpage';
import {
  checkExtraArgsConflict,
  effectiveRoleHarness,
  harnessesForRole,
  hasEmptyInstructionOverwrite,
  preservedExtraArgsFor,
  provenanceBadgeLabel,
  roleMetaFor,
  roleRowHasContent,
  roleStepUpHasSecondaryFields,
  type ExtraArgsConflictCheck,
  type SettingsRoleMeta,
} from './model';
import { ProvenancePanel } from './ProvenancePanel';
import {
  AfterTriesField,
  EffortField,
  HarnessField,
  ModeField,
  ModelField,
  NotesField,
  RoleFeaturesSection,
  RoleFields,
  ServiceTierField,
} from './RoleFields';
import { ghostActionButton, hairlineGroup, stepUpPrimaryGrid } from './secondaryStyles';
import {
  bannerBox,
  bannerTitle,
  barGroup,
  chipRow,
  collapsibleToggle,
  formGrid,
  hintText,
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

function StepUpSecondaryFields({
  labelPrefix,
  stepUp,
  resolved,
  isPipeline,
  disabled,
  onChange,
}: {
  labelPrefix: string;
  stepUp: RoleStepUpSettings;
  resolved: ReturnType<typeof resolveCatalogChoice>;
  isPipeline: boolean;
  disabled: boolean;
  onChange: (next: RoleStepUpSettings) => void;
}) {
  return (
    <div className={hairlineGroup} data-testid="settings-stepup-more-fields">
      <div className={formGrid}>
        <EffortField
          labelPrefix={labelPrefix}
          row={stepUp}
          efforts={resolved.efforts}
          defaultEffort={resolved.defaultEffort}
          disabled={disabled}
          onChange={(next) => onChange(next as RoleStepUpSettings)}
        />
        {!isPipeline ? (
          <ModeField
            labelPrefix={labelPrefix}
            row={stepUp}
            agent={resolved.agent}
            disabled={disabled}
            onChange={(next) => onChange(next as RoleStepUpSettings)}
          />
        ) : null}
        <ServiceTierField
          labelPrefix={labelPrefix}
          row={stepUp}
          model={resolved.model}
          disabled={disabled}
          onChange={(next) => onChange(next as RoleStepUpSettings)}
        />
      </div>
      <RoleFeaturesSection
        features={resolved.model?.features ?? []}
        row={stepUp}
        disabled={disabled}
        onChange={(next) => onChange(next as RoleStepUpSettings)}
      />
      <NotesField
        labelPrefix={labelPrefix}
        row={stepUp}
        disabled={disabled}
        onChange={(next) => onChange(next as RoleStepUpSettings)}
      />
    </div>
  );
}

function StepUpMoreToggle({
  moreOpen,
  hasSecondary,
  hasStepUpError,
  onToggle,
}: {
  moreOpen: boolean;
  hasSecondary: boolean;
  hasStepUpError: boolean;
  onToggle: () => void;
}) {
  const showChip = !moreOpen && (hasStepUpError || hasSecondary);
  return (
    <button
      type="button"
      className={collapsibleToggle}
      aria-expanded={moreOpen}
      data-testid="settings-stepup-more-toggle"
      onClick={onToggle}
    >
      <span>
        {moreOpen ? '▾' : '▸'} More step-up options (effort, mode, tier, features, notes)
      </span>
      {showChip ? (
        <span className={statusChip({ tone: hasStepUpError ? 'alarm' : 'quiet' })}>
          {hasStepUpError ? 'error' : 'configured'}
        </span>
      ) : null}
    </button>
  );
}

function StepUpEnabledBody(props: {
  roleMeta: SettingsRoleMeta;
  stepUp: RoleStepUpSettings;
  harnesses: RoleAgentChoice[];
  inheritedHarness: string | undefined;
  modelOptionsPending: boolean;
  disabled: boolean;
  moreOpen: boolean;
  hasSecondary: boolean;
  hasStepUpError: boolean;
  onToggleMore: () => void;
  onChange: (next: RoleStepUpSettings) => void;
}) {
  const { roleMeta, stepUp, harnesses, inheritedHarness, disabled, moreOpen, onChange } = props;
  const labelPrefix = `${roleMeta.label} step-up`;
  const effectiveHarness = stepUp.harness || inheritedHarness;
  const resolved = resolveCatalogChoice(harnesses, {
    agentId: effectiveHarness,
    modelId: stepUp.model,
    effortId: stepUp.effort,
  });
  const isPipeline = effectiveHarness === CURATOR_PIPELINE_AGENT_ID;
  const onRowChange = (next: RoleRowSettings | RoleStepUpSettings) =>
    onChange(next as RoleStepUpSettings);
  return (
    <>
      <div className={stepUpPrimaryGrid({ columns: roleMeta.supportsAfterTries ? 'three' : 'two' })}>
        <HarnessField
          labelPrefix={labelPrefix}
          row={stepUp}
          harnesses={harnesses}
          inheritedHarness={inheritedHarness}
          disabled={disabled}
          onChange={onRowChange}
        />
        <ModelField
          labelPrefix={labelPrefix}
          row={stepUp}
          agent={resolved.agent}
          models={resolved.models}
          nativeDefault={resolved.nativeDefaultModel}
          pending={props.modelOptionsPending}
          disabled={disabled}
          onChange={onRowChange}
        />
        {roleMeta.supportsAfterTries ? (
          <AfterTriesField
            labelPrefix={labelPrefix}
            row={stepUp}
            disabled={disabled}
            onChange={onChange}
          />
        ) : null}
      </div>
      <StepUpMoreToggle
        moreOpen={moreOpen}
        hasSecondary={props.hasSecondary}
        hasStepUpError={props.hasStepUpError}
        onToggle={props.onToggleMore}
      />
      {moreOpen ? (
        <StepUpSecondaryFields
          labelPrefix={labelPrefix}
          stepUp={stepUp}
          resolved={resolved}
          isPipeline={isPipeline}
          disabled={disabled}
          onChange={onChange}
        />
      ) : null}
    </>
  );
}

function StepUpSection({
  roleMeta,
  stepUp,
  harnesses,
  inheritedHarness,
  modelOptionsPending,
  forceOpenSeq,
  disabled,
  onChange,
}: {
  roleMeta: SettingsRoleMeta;
  stepUp: RoleStepUpSettings | undefined;
  harnesses: RoleAgentChoice[];
  inheritedHarness: string | undefined;
  modelOptionsPending: boolean;
  forceOpenSeq?: number;
  disabled: boolean;
  onChange: (next: RoleStepUpSettings | undefined) => void;
}) {
  const hasSecondary = roleStepUpHasSecondaryFields(stepUp);
  const hasStepUpError = hasEmptyInstructionOverwrite(stepUp?.notes);
  const [moreOpen, toggleMoreOpen] = useErrorAwareDisclosure(
    roleMeta.id,
    hasStepUpError,
    forceOpenSeq,
  );

  if (!roleMeta.supportsStepUp) return null;
  const enabled = stepUp !== undefined;

  return (
    <div className={hairlineGroup} data-testid="settings-stepup-section">
      <div className={sectionHead}>
        <div>
          <h3 className={sectionTitle}>Step-Up Alternative</h3>
          <span className={hintText}>Offered after repeated review failures</span>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={enabled}
          aria-label={`Enable step-up for ${roleMeta.label}`}
          className={switchButton({ checked: enabled })}
          disabled={disabled}
          onClick={() => onChange(enabled ? undefined : {})}
        >
          {enabled ? 'Enabled' : 'Off'}
        </button>
      </div>
      {enabled ? (
        <StepUpEnabledBody
          roleMeta={roleMeta}
          stepUp={stepUp}
          harnesses={harnesses}
          inheritedHarness={inheritedHarness}
          modelOptionsPending={modelOptionsPending}
          disabled={disabled}
          moreOpen={moreOpen}
          hasSecondary={hasSecondary}
          hasStepUpError={hasStepUpError}
          onToggleMore={toggleMoreOpen}
          onChange={onChange}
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
    <div className={hairlineGroup} data-testid="settings-level-override">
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
  forceOpenSeq?: number;
  disabled: boolean;
  onLevelRowChange: (next: RoleRowSettings) => void;
  onToggleRemoveExtraArgs: (path: string, remove: boolean) => void;
  onSelectRepo: (repoId: string | null) => void;
}

function computeAdvancedMeta(
  roleMeta: SettingsRoleMeta,
  levelRow: RoleRowSettings | undefined,
  preservedExtraArgs: PreservedExtraArgs,
  levelConflict: ExtraArgsConflictCheck,
) {
  const flatFlags = preservedExtraArgsFor(preservedExtraArgs, roleMeta.id, null);
  const levelFlags = roleMeta.effectiveLevel
    ? preservedExtraArgsFor(preservedExtraArgs, roleMeta.id, roleMeta.effectiveLevel)
    : [];
  const extraCount = flatFlags.length + levelFlags.length;
  const hasActiveError =
    levelConflict.required ||
    hasEmptyInstructionOverwrite(levelRow?.notes) ||
    hasEmptyInstructionOverwrite(levelRow?.stepUp?.notes);
  const populated = roleRowHasContent(levelRow) || extraCount > 0 || hasActiveError;
  const chipLabel = extraCount > 0 ? `${extraCount} extraArgs` : 'level override';
  return { flatFlags, levelFlags, hasActiveError, populated, chipLabel };
}

function AdvancedSection(props: AdvancedSectionProps) {
  const { roleMeta, levelRow, preservedExtraArgs, levelConflict } = props;
  const meta = computeAdvancedMeta(roleMeta, levelRow, preservedExtraArgs, levelConflict);
  const [open, toggleOpen] = useErrorAwareDisclosure(
    roleMeta.id,
    meta.hasActiveError,
    props.forceOpenSeq,
  );

  return (
    <div className={hairlineGroup} data-testid="settings-advanced-section">
      <button
        type="button"
        className={collapsibleToggle}
        aria-expanded={open}
        data-testid="settings-advanced-toggle"
        onClick={toggleOpen}
      >
        <span>
          {open ? '▾' : '▸'} Advanced (Level Override, Preserved ExtraArgs &amp; Provenance)
        </span>
        {!open && meta.populated ? (
          <span className={statusChip({ tone: meta.hasActiveError ? 'warn' : 'quiet' })}>
            {meta.chipLabel}
          </span>
        ) : null}
      </button>
      {open ? (
        <>
          <PreservedExtraArgsChips
            roleMeta={roleMeta}
            flatFlags={meta.flatFlags}
            levelFlags={meta.levelFlags}
          />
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
          <div className={hairlineGroup}>
            <ProvenancePanel
              roleId={roleMeta.id}
              level={roleMeta.effectiveLevel}
              provenance={props.provenance}
              availableRepos={props.availableRepos}
              selectedRepo={props.selectedRepo}
              onSelectRepo={props.onSelectRepo}
            />
          </div>
        </>
      ) : null}
    </div>
  );
}

function inspectorProvenanceText(
  provenance: SettingsProvenance,
  roleMeta: SettingsRoleMeta,
  hasOverrides: boolean,
): string {
  const label = provenanceBadgeLabel(provenance, roleMeta.id, roleMeta.effectiveLevel);
  if (label === 'host + repo') return 'Host + repo override';
  if (label === 'repo override') return 'Repo override';
  if (label === 'host profile') return hasOverrides ? 'User + host profile' : 'Host profile';
  return hasOverrides ? 'User override' : 'Host default';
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

export interface RoleErrorJumpRequest {
  roleId: string;
  section: 'base' | 'stepup' | 'advanced';
  targetLabel: string;
  seq: number;
}

export interface RoleEditorProps {
  active: boolean;
  hostOnline: boolean;
  roleId: string;
  draft: EditableSettings;
  catalog: SettingsCatalogSnapshot;
  catalogGeneration: number;
  preservedExtraArgs: PreservedExtraArgs;
  removedExtraArgs: ReadonlySet<string>;
  provenance: SettingsProvenance;
  availableRepos: string[];
  selectedRepo: string | null;
  roleDirty: boolean;
  disabled: boolean;
  escapeBlocked?: boolean;
  focusSeq?: number;
  errorJumpRequest?: RoleErrorJumpRequest | null;
  onBack: () => void;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
  onRevertRole: (roleId: string) => void;
  onClearRoleOverrides: (roleId: string) => void;
  onToggleRemoveExtraArgs: (path: string, remove: boolean) => void;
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

function RoleDrawerActions({
  roleMeta,
  provenanceText,
  roleDirty,
  hasOverrides,
  disabled,
  onRevert,
  onClear,
}: {
  roleMeta: SettingsRoleMeta;
  provenanceText: string;
  roleDirty: boolean;
  hasOverrides: boolean;
  disabled: boolean;
  onRevert: () => void;
  onClear: () => void;
}) {
  return (
    <>
      <span className={hintText} data-testid="settings-inspector-provenance">
        {provenanceText}
      </span>
      {roleDirty ? (
        <button
          type="button"
          className={ghostActionButton}
          data-testid="settings-revert-role"
          disabled={disabled}
          onClick={onRevert}
        >
          Revert {roleMeta.label} edits
        </button>
      ) : null}
      <button
        type="button"
        className={ghostActionButton}
        data-testid="settings-clear-role-overrides"
        disabled={disabled || !hasOverrides}
        onClick={onClear}
      >
        Clear overrides
      </button>
    </>
  );
}

function jumpSeqForSection(
  jump: RoleErrorJumpRequest | null | undefined,
  roleId: string,
  section: RoleErrorJumpRequest['section'],
): number {
  return jump?.roleId === roleId && jump.section === section ? jump.seq : 0;
}

function RoleEditorBody({
  props,
  roleMeta,
  row,
  levelRow,
  options,
  updaters,
  flatConflict,
  levelConflict,
}: {
  props: RoleEditorProps;
  roleMeta: SettingsRoleMeta;
  row: RoleRowSettings;
  levelRow: RoleRowSettings | undefined;
  options: ReturnType<typeof useRoleEditorOptions>;
  updaters: ReturnType<typeof makeRoleUpdaters>;
  flatConflict: ExtraArgsConflictCheck;
  levelConflict: ExtraArgsConflictCheck;
}) {
  return (
    <>
      <RoleFields
        labelPrefix={roleMeta.label}
        row={row}
        harnesses={options.baseOptions.agents}
        inheritedHarness={props.draft.spawn.harness}
        modelOptionsPending={options.baseOptions.pending}
        disabled={props.disabled}
        includeNotes={false}
        onChange={updaters.onBaseChange}
      />
      <ExtraArgsPrompt
        conflict={flatConflict}
        confirmed={props.removedExtraArgs.has(flatConflict.path)}
        disabled={props.disabled}
        onToggle={(remove) => props.onToggleRemoveExtraArgs(flatConflict.path, remove)}
      />
      <StepUpSection
        roleMeta={roleMeta}
        stepUp={row.stepUp}
        harnesses={options.stepOptions.agents}
        inheritedHarness={options.baseEffHarness}
        modelOptionsPending={options.stepOptions.pending}
        forceOpenSeq={jumpSeqForSection(props.errorJumpRequest, roleMeta.id, 'stepup')}
        disabled={props.disabled}
        onChange={updaters.onStepUpChange}
      />
      <NotesField
        labelPrefix={roleMeta.label}
        row={row}
        disabled={props.disabled}
        onChange={updaters.onBaseChange}
      />
      <AdvancedSection
        roleMeta={roleMeta}
        levelRow={levelRow}
        harnesses={options.levelOptions.agents}
        inheritedLevelHarness={options.baseEffHarness}
        levelPending={options.levelOptions.pending}
        preservedExtraArgs={props.preservedExtraArgs}
        levelConflict={levelConflict}
        removedExtraArgs={props.removedExtraArgs}
        provenance={props.provenance}
        availableRepos={props.availableRepos}
        selectedRepo={props.selectedRepo}
        forceOpenSeq={jumpSeqForSection(props.errorJumpRequest, roleMeta.id, 'advanced')}
        disabled={props.disabled}
        onLevelRowChange={updaters.onLevelChange}
        onToggleRemoveExtraArgs={props.onToggleRemoveExtraArgs}
        onSelectRepo={props.onSelectRepo}
      />
    </>
  );
}

export function RoleEditor(props: RoleEditorProps) {
  const { roleId, draft, preservedExtraArgs, roleDirty, disabled } = props;
  const roleMeta = roleMetaFor(roleId);
  const row: RoleRowSettings = draft.roles[roleId] ?? {};
  const level = roleMeta.effectiveLevel;
  const levelRow = level ? draft.rolesPerLevel[level]?.[roleId] : undefined;
  const hasOverrides = roleRowHasContent(row) || roleRowHasContent(levelRow);
  const provenanceText = inspectorProvenanceText(props.provenance, roleMeta, hasOverrides);
  const options = useRoleEditorOptions({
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
  const jump = props.errorJumpRequest;

  useEffect(() => {
    if (!jump || jump.roleId !== roleId) return;
    const timer = window.setTimeout(() => {
      focusControlByAriaLabel('settings-role-editor', jump.targetLabel);
    }, 0);
    return () => window.clearTimeout(timer);
  }, [jump, roleId]);

  return (
    <DetailSubpage
      title={roleMeta.label}
      subtitle={roleMeta.subtitle}
      titleTestId="settings-inspector-title"
      ariaLabel={`Edit ${roleMeta.label} settings`}
      testId="settings-role-editor"
      backLabel="← Back to Agent Roles"
      backTestId="settings-back-to-roles"
      escapeBlocked={props.escapeBlocked}
      focusSeq={props.focusSeq}
      onBack={props.onBack}
      headerActions={
        <RoleDrawerActions
          roleMeta={roleMeta}
          provenanceText={provenanceText}
          roleDirty={roleDirty}
          hasOverrides={hasOverrides}
          disabled={disabled}
          onRevert={() => props.onRevertRole(roleId)}
          onClear={() => props.onClearRoleOverrides(roleId)}
        />
      }
    >
      <RoleEditorBody
        props={props}
        roleMeta={roleMeta}
        row={row}
        levelRow={levelRow}
        options={options}
        updaters={updaters}
        flatConflict={flatConflict}
        levelConflict={levelConflict}
      />
    </DetailSubpage>
  );
}
