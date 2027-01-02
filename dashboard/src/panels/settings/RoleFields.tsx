import { useState } from 'react';

import {
  CURATOR_PIPELINE_AGENT_ID,
  matchesChoice,
  matchesModelChoice,
  resolveCatalogChoice,
  unavailableModelReason,
  type RoleAgentChoice,
  type RoleEffortChoice,
  type RoleFeatureChoice,
  type RoleModelChoice,
} from '../../data/paseoCatalog';
import type { RoleRowSettings, RoleStepUpSettings } from '../../data/settingsApi';
import { CatalogFeatureControl, type FeatureValue } from '../../grammar/CatalogFeatureControl';
import { launcherButton, launcherSelect } from '../../grammar/viewTabLook';
import {
  applyInstructionTextChange,
  effectiveServiceTier,
  hasEmptyInstructionOverwrite,
  parseInstructionNotes,
  switchInstructionMode,
  type InstructionMode,
} from './model';
import {
  afterTriesBox,
  afterTriesInput,
  afterTriesUnit,
  hairlineGroup,
  segmentedGroup,
  segmentedOption,
} from './secondaryStyles';
import {
  barGroup,
  errorText,
  featureList,
  fieldBox,
  fieldLabel,
  formGrid,
  hintText,
  inlineInputRow,
  notesTextarea,
  sectionHead,
  sectionTitle,
  textInput,
  warningText,
} from './styles';

export type EditableRow = RoleRowSettings | RoleStepUpSettings;

export function setRowStringField(
  row: EditableRow,
  field: 'harness' | 'model' | 'effort' | 'mode' | 'notes',
  value: string | undefined,
): EditableRow {
  const next = { ...row };
  if (value === undefined || value === '') delete next[field];
  else next[field] = value;
  return next;
}

function setRowServiceTier(row: EditableRow, value: string | undefined): EditableRow {
  const next = { ...row };
  const features = next.featureValues ? { ...next.featureValues } : undefined;
  if (features && 'service_tier' in features) {
    delete features.service_tier;
    if (Object.keys(features).length > 0) next.featureValues = features;
    else delete next.featureValues;
  }
  if (!value) delete next.serviceTier;
  else next.serviceTier = value;
  return next;
}

function setRowFeature(
  row: EditableRow,
  featureId: string,
  value: FeatureValue | undefined,
): EditableRow {
  if (featureId === 'service_tier') {
    return setRowServiceTier(row, typeof value === 'string' ? value : undefined);
  }
  const features = { ...row.featureValues };
  if (value === undefined) delete features[featureId];
  else features[featureId] = value;
  const next = { ...row };
  if (Object.keys(features).length > 0) next.featureValues = features;
  else delete next.featureValues;
  return next;
}

function serviceTierOptions(model: RoleModelChoice | undefined): RoleEffortChoice[] {
  if (model?.serviceTiers && model.serviceTiers.length > 0) return model.serviceTiers;
  return model?.features?.find((f) => f.id === 'service_tier')?.options ?? [];
}

export function HarnessField({
  labelPrefix,
  row,
  harnesses,
  inheritedHarness,
  disabled,
  onChange,
}: {
  labelPrefix: string;
  row: EditableRow;
  harnesses: RoleAgentChoice[];
  inheritedHarness: string | undefined;
  disabled: boolean;
  onChange: (next: EditableRow) => void;
}) {
  const value = row.harness ?? '';
  const matched = harnesses.find((agent) => matchesChoice(agent, value));
  const stale = Boolean(value) && !matched;
  const selectValue = matched ? matched.id : value;
  return (
    <label className={fieldBox}>
      <span className={fieldLabel}>Harness</span>
      <select
        className={launcherSelect}
        aria-label={`${labelPrefix} harness`}
        disabled={disabled}
        value={selectValue}
        onChange={(event) => onChange(setRowStringField(row, 'harness', event.target.value))}
      >
        <option value="">
          {inheritedHarness ? `Inherit (${inheritedHarness})` : 'Host default'}
        </option>
        {harnesses.map((agent) => (
          <option key={agent.id} value={agent.id}>
            {agent.label}
          </option>
        ))}
        {stale ? <option value={value}>{value} · no longer listed</option> : null}
      </select>
    </label>
  );
}

function resolveModelSelection(
  value: string,
  agent: RoleAgentChoice | undefined,
  models: RoleModelChoice[],
) {
  const matched = value ? models.find((m) => matchesModelChoice(agent?.id, m, value)) : undefined;
  const stale = Boolean(value) && agent?.modelsKnown !== false && !matched;
  return {
    selectValue: matched ? matched.id : value,
    stale,
    unavailable: unavailableModelReason(matched),
  };
}

export function ModelField({
  labelPrefix,
  row,
  agent,
  models,
  nativeDefault,
  pending,
  disabled,
  onChange,
}: {
  labelPrefix: string;
  row: EditableRow;
  agent: RoleAgentChoice | undefined;
  models: RoleModelChoice[];
  nativeDefault: RoleModelChoice | undefined;
  pending: boolean;
  disabled: boolean;
  onChange: (next: EditableRow) => void;
}) {
  const value = row.model ?? '';
  const { selectValue, stale, unavailable } = resolveModelSelection(value, agent, models);
  return (
    <label className={fieldBox}>
      <span className={fieldLabel}>Model{pending ? ' · options pending' : ''}</span>
      <select
        className={launcherSelect}
        aria-label={`${labelPrefix} model`}
        aria-busy={pending || undefined}
        disabled={disabled}
        value={selectValue}
        onChange={(event) => onChange(setRowStringField(row, 'model', event.target.value))}
      >
        <option value="">
          {nativeDefault ? `Default (${nativeDefault.label})` : 'Host default'}
        </option>
        {models.map((model) => (
          <option key={model.id} value={model.id} title={model.unavailableReason}>
            {model.label}
            {model.available === false ? ' (unavailable)' : ''}
          </option>
        ))}
        {stale ? <option value={value}>{value} · no longer listed</option> : null}
      </select>
      {unavailable ? <span className={warningText}>{unavailable}</span> : null}
    </label>
  );
}

export function EffortField({
  labelPrefix,
  row,
  efforts,
  defaultEffort,
  disabled,
  onChange,
}: {
  labelPrefix: string;
  row: EditableRow;
  efforts: RoleEffortChoice[];
  defaultEffort: RoleEffortChoice | undefined;
  disabled: boolean;
  onChange: (next: EditableRow) => void;
}) {
  const value = row.effort ?? '';
  const matched = value ? efforts.find((e) => matchesChoice(e, value)) : undefined;
  const stale = Boolean(value) && !matched;
  const selectValue = matched ? matched.id : value;
  if (efforts.length === 0 && !value) return null;
  return (
    <label className={fieldBox}>
      <span className={fieldLabel}>Effort</span>
      <select
        className={launcherSelect}
        aria-label={`${labelPrefix} effort`}
        disabled={disabled}
        value={selectValue}
        onChange={(event) => onChange(setRowStringField(row, 'effort', event.target.value))}
      >
        <option value="">
          {defaultEffort ? `Default (${defaultEffort.label})` : 'Model default'}
        </option>
        {efforts.map((effort) => (
          <option key={effort.id} value={effort.id}>
            {effort.label}
          </option>
        ))}
        {stale ? <option value={value}>{value} · no longer listed</option> : null}
      </select>
    </label>
  );
}

function CustomModeInput({
  labelPrefix,
  disabled,
  onApply,
}: {
  labelPrefix: string;
  disabled: boolean;
  onApply: (mode: string) => void;
}) {
  const [customDraft, setCustomDraft] = useState('');
  const submit = () => {
    const trimmed = customDraft.trim();
    if (!trimmed) return;
    onApply(trimmed);
    setCustomDraft('');
  };
  return (
    <div className={inlineInputRow}>
      <input
        type="text"
        className={textInput}
        aria-label={`${labelPrefix} custom mode`}
        placeholder="custom-mode-id"
        disabled={disabled}
        value={customDraft}
        onChange={(event) => setCustomDraft(event.target.value)}
      />
      <button
        type="button"
        className={launcherButton({ selected: false })}
        disabled={disabled || !customDraft.trim()}
        onClick={submit}
      >
        Set mode
      </button>
    </div>
  );
}

function resolveModeSelection(value: string, agent: RoleAgentChoice | undefined) {
  const modes = agent?.modes ?? [];
  const matched = value ? modes.find((m) => matchesChoice(m, value)) : undefined;
  const isCustomUnlisted = Boolean(value) && agent?.modesKnown !== false && !matched;
  return {
    modes,
    selectValue: matched ? matched.id : value,
    isCustomUnlisted,
    defaultLabel: agent?.defaultModeId ? `Default (${agent.defaultModeId})` : 'Host default',
  };
}

export function ModeField({
  labelPrefix,
  row,
  agent,
  disabled,
  onChange,
}: {
  labelPrefix: string;
  row: EditableRow;
  agent: RoleAgentChoice | undefined;
  disabled: boolean;
  onChange: (next: EditableRow) => void;
}) {
  const [showCustomInput, setShowCustomInput] = useState(false);
  const value = row.mode ?? '';
  const { modes, selectValue, isCustomUnlisted, defaultLabel } = resolveModeSelection(value, agent);
  return (
    <div className={fieldBox}>
      <label className={fieldBox}>
        <span className={fieldLabel}>Mode</span>
        <select
          className={launcherSelect}
          aria-label={`${labelPrefix} mode`}
          disabled={disabled}
          value={selectValue}
          onChange={(event) => {
            if (event.target.value === '__custom__') {
              setShowCustomInput(true);
              return;
            }
            setShowCustomInput(false);
            onChange(setRowStringField(row, 'mode', event.target.value));
          }}
        >
          <option value="">{defaultLabel}</option>
          {modes.map((mode) => (
            <option key={mode.id} value={mode.id}>
              {mode.label}
            </option>
          ))}
          {isCustomUnlisted ? <option value={value}>{value} · no longer listed</option> : null}
          <option value="__custom__">Custom mode…</option>
        </select>
      </label>
      {showCustomInput ? (
        <CustomModeInput
          labelPrefix={labelPrefix}
          disabled={disabled}
          onApply={(mode) => {
            onChange(setRowStringField(row, 'mode', mode));
            setShowCustomInput(false);
          }}
        />
      ) : null}
      {isCustomUnlisted ? (
        <span role="status" className={warningText} data-testid="settings-custom-mode-warning">
          Mode &ldquo;{value}&rdquo; is not listed by {agent?.label ?? 'this harness'}; it will be
          passed through as named.
        </span>
      ) : null}
    </div>
  );
}

export function ServiceTierField({
  labelPrefix,
  row,
  model,
  disabled,
  onChange,
}: {
  labelPrefix: string;
  row: EditableRow;
  model: RoleModelChoice | undefined;
  disabled: boolean;
  onChange: (next: EditableRow) => void;
}) {
  const tiers = serviceTierOptions(model);
  const value = effectiveServiceTier(row) ?? '';
  const matched = value ? tiers.find((t) => matchesChoice(t, value)) : undefined;
  const stale = Boolean(value) && tiers.length > 0 && !matched;
  const selectValue = matched ? matched.id : value;
  if (tiers.length === 0 && !value) return null;
  return (
    <label className={fieldBox}>
      <span className={fieldLabel}>Service Tier</span>
      <select
        className={launcherSelect}
        aria-label={`${labelPrefix} service tier`}
        disabled={disabled}
        value={selectValue}
        onChange={(event) => onChange(setRowServiceTier(row, event.target.value || undefined))}
      >
        <option value="">Provider default</option>
        {tiers.map((tier) => (
          <option key={tier.id} value={tier.id}>
            {tier.label}
          </option>
        ))}
        {stale ? <option value={value}>{value} · no longer listed</option> : null}
      </select>
    </label>
  );
}

export function AfterTriesField({
  labelPrefix,
  row,
  disabled,
  onChange,
}: {
  labelPrefix: string;
  row: RoleStepUpSettings;
  disabled: boolean;
  onChange: (next: RoleStepUpSettings) => void;
}) {
  const raw = row.afterTries;
  return (
    <label className={fieldBox}>
      <span className={fieldLabel}>After Tries</span>
      <span className={afterTriesBox}>
        <input
          type="number"
          min={1}
          step={1}
          className={afterTriesInput}
          aria-label={`${labelPrefix} after tries`}
          placeholder="3"
          disabled={disabled}
          value={raw === undefined ? '' : String(raw)}
          onChange={(event) => {
            const text = event.target.value.trim();
            const next = { ...row };
            if (!text) {
              delete next.afterTries;
            } else {
              const parsed = Number.parseInt(text, 10);
              if (Number.isInteger(parsed) && parsed >= 1) next.afterTries = parsed;
            }
            onChange(next);
          }}
        />
        <span className={afterTriesUnit} aria-hidden="true">
          rounds
        </span>
      </span>
    </label>
  );
}

export function RoleFeaturesSection({
  features,
  row,
  disabled,
  onChange,
}: {
  features: RoleFeatureChoice[];
  row: EditableRow;
  disabled: boolean;
  onChange: (next: EditableRow) => void;
}) {
  const visibleFeatures = features.filter((feature) => feature.id !== 'service_tier');
  const offeredIds = new Set(features.map((f) => f.id));
  const unlistedKeys = Object.keys(row.featureValues ?? {}).filter(
    (key) => key !== 'service_tier' && !offeredIds.has(key),
  );
  if (visibleFeatures.length === 0 && unlistedKeys.length === 0) return null;
  return (
    <div className={featureList} data-testid="settings-features-strip">
      {visibleFeatures.map((feature) => (
        <CatalogFeatureControl
          key={feature.id}
          feature={feature}
          defaultValue={feature.value}
          value={row.featureValues?.[feature.id]}
          disabled={disabled}
          allowPermissionBearing={true}
          variant="settings"
          onChange={(nextVal) => onChange(setRowFeature(row, feature.id, nextVal))}
        />
      ))}
      {unlistedKeys.map((key) => (
        <div key={key} className={inlineInputRow}>
          <span className={warningText}>
            {key}: {String(row.featureValues?.[key])} · no longer listed
          </span>
          <button
            type="button"
            className={launcherButton({ selected: false })}
            disabled={disabled}
            onClick={() => onChange(setRowFeature(row, key, undefined))}
          >
            Remove
          </button>
        </div>
      ))}
    </div>
  );
}

function InstructionModeToggle({
  labelPrefix,
  mode,
  disabled,
  onSelect,
}: {
  labelPrefix: string;
  mode: InstructionMode;
  disabled: boolean;
  onSelect: (target: InstructionMode) => void;
}) {
  const caption =
    mode === 'overwrite' ? 'Replaces baseline on next launch' : 'Appended below baseline';
  return (
    <div className={barGroup}>
      <div
        role="radiogroup"
        aria-label={`${labelPrefix} instruction mode`}
        className={segmentedGroup}
        data-testid="settings-instructions-mode"
      >
        <button
          type="button"
          role="radio"
          aria-checked={mode === 'append'}
          className={segmentedOption({ selected: mode === 'append' })}
          disabled={disabled}
          onClick={() => onSelect('append')}
        >
          Append
        </button>
        <button
          type="button"
          role="radio"
          aria-checked={mode === 'overwrite'}
          className={segmentedOption({ selected: mode === 'overwrite' })}
          disabled={disabled}
          onClick={() => onSelect('overwrite')}
        >
          Overwrite
        </button>
      </div>
      <span className={hintText}>{caption}</span>
    </div>
  );
}

export function NotesField({
  labelPrefix,
  row,
  disabled,
  onChange,
}: {
  labelPrefix: string;
  row: EditableRow;
  disabled: boolean;
  onChange: (next: EditableRow) => void;
}) {
  const parsed = parseInstructionNotes(row.notes);
  const emptyOverwrite = hasEmptyInstructionOverwrite(row.notes);

  const handleModeSwitch = (target: InstructionMode) => {
    if (target === parsed.mode) return;
    const nextNotes = switchInstructionMode(row.notes, parsed.mode, target);
    onChange(setRowStringField(row, 'notes', nextNotes));
  };

  return (
    <div className={hairlineGroup} data-testid="settings-instructions-block">
      <div className={sectionHead}>
        <span className={sectionTitle}>Instructions</span>
        <InstructionModeToggle
          labelPrefix={labelPrefix}
          mode={parsed.mode}
          disabled={disabled}
          onSelect={handleModeSwitch}
        />
      </div>
      <textarea
        className={notesTextarea}
        aria-label={`${labelPrefix} instructions`}
        disabled={disabled}
        placeholder={
          parsed.mode === 'overwrite'
            ? 'Replacement instructions that replace the role baseline on next launch.'
            : 'Additional instructions appended below the role baseline.'
        }
        value={parsed.body}
        onChange={(event) => {
          const result = applyInstructionTextChange(parsed.mode, event.target.value);
          onChange(setRowStringField(row, 'notes', result.notes));
        }}
      />
      {emptyOverwrite ? (
        <span role="alert" className={errorText} data-testid="settings-empty-overwrite-error">
          Instructions are in Overwrite mode without replacement text; add instructions or switch
          to Append.
        </span>
      ) : null}
    </div>
  );
}

function RolePrimaryGrid({
  labelPrefix,
  row,
  harnesses,
  inheritedHarness,
  modelOptionsPending,
  disabled,
  showAfterTries,
  resolved,
  isPipeline,
  onChange,
}: RoleFieldsProps & {
  resolved: ReturnType<typeof resolveCatalogChoice>;
  isPipeline: boolean;
}) {
  return (
    <div className={formGrid}>
      <HarnessField
        labelPrefix={labelPrefix}
        row={row}
        harnesses={harnesses}
        inheritedHarness={inheritedHarness}
        disabled={disabled}
        onChange={onChange}
      />
      <ModelField
        labelPrefix={labelPrefix}
        row={row}
        agent={resolved.agent}
        models={resolved.models}
        nativeDefault={resolved.nativeDefaultModel}
        pending={modelOptionsPending}
        disabled={disabled}
        onChange={onChange}
      />
      <EffortField
        labelPrefix={labelPrefix}
        row={row}
        efforts={resolved.efforts}
        defaultEffort={resolved.defaultEffort}
        disabled={disabled}
        onChange={onChange}
      />
      {!isPipeline ? (
        <ModeField
          labelPrefix={labelPrefix}
          row={row}
          agent={resolved.agent}
          disabled={disabled}
          onChange={onChange}
        />
      ) : null}
      <ServiceTierField
        labelPrefix={labelPrefix}
        row={row}
        model={resolved.model}
        disabled={disabled}
        onChange={onChange}
      />
      {showAfterTries ? (
        <AfterTriesField
          labelPrefix={labelPrefix}
          row={row as RoleStepUpSettings}
          disabled={disabled}
          onChange={onChange}
        />
      ) : null}
    </div>
  );
}

export interface RoleFieldsProps {
  labelPrefix: string;
  row: EditableRow;
  harnesses: RoleAgentChoice[];
  inheritedHarness: string | undefined;
  modelOptionsPending: boolean;
  disabled: boolean;
  showAfterTries?: boolean;
  includeNotes?: boolean;
  onChange: (next: EditableRow) => void;
}

export function RoleFields(props: RoleFieldsProps) {
  const { labelPrefix, row, harnesses, inheritedHarness, disabled, includeNotes = true, onChange } =
    props;
  const effectiveHarness = row.harness || inheritedHarness;
  const resolved = resolveCatalogChoice(harnesses, {
    agentId: effectiveHarness,
    modelId: row.model,
    effortId: row.effort,
  });
  const isPipeline = effectiveHarness === CURATOR_PIPELINE_AGENT_ID;
  return (
    <>
      <RolePrimaryGrid {...props} resolved={resolved} isPipeline={isPipeline} />
      <RoleFeaturesSection
        features={resolved.model?.features ?? []}
        row={row}
        disabled={disabled}
        onChange={onChange}
      />
      {includeNotes ? (
        <NotesField labelPrefix={labelPrefix} row={row} disabled={disabled} onChange={onChange} />
      ) : null}
    </>
  );
}
