import { css, cva } from '../../styled-system/css';
import { matchesChoice, type RoleFeatureChoice } from '../data/paseoCatalog';
import { launcherButton, launcherChip, launcherSelect } from './viewTabLook';

export type FeatureValue = boolean | string;

const launcherFeatureField = css({
  display: 'grid',
  flexGrow: '0',
  flexShrink: 1.25,
  flexBasis: 'auto',
  minWidth: '6rem',
  maxWidth: '10rem',
  '@media (min-width: 90rem)': { minWidth: '4.5rem' },
});

const settingsFeatureRow = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
  paddingBlock: '0.35rem',
  paddingInline: '0.5rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bg',
});

const settingsFeatureLabel = css({
  display: 'inline-flex',
  alignItems: 'center',
  gap: '0.4rem',
  fontSize: '0.76rem',
  color: 'ink',
  minWidth: '0',
});

const settingsFeatureControlWrap = css({
  display: 'inline-flex',
  alignItems: 'center',
  gap: '0.35rem',
  minWidth: '0',
});

const settingsSelectWrap = css({
  minWidth: '10rem',
  maxWidth: '16rem',
});

const permissionBadge = css({
  fontSize: '0.64rem',
  letterSpacing: '0.06em',
  textTransform: 'uppercase',
  paddingInline: '0.35rem',
  paddingBlock: '0.08rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'amber',
  borderRadius: '2px',
  color: 'amber',
  background: 'bgPanel',
});

const switchButton = cva({
  base: {
    font: 'inherit',
    fontSize: '0.72rem',
    letterSpacing: '0.06em',
    textTransform: 'uppercase',
    paddingInline: '0.6rem',
    paddingBlock: '0.24rem',
    borderWidth: '1px',
    borderStyle: 'solid',
    borderRadius: '2px',
    cursor: 'pointer',
    background: 'bgPanel',
    transition: 'border-color 120ms ease, color 120ms ease',
    _focusVisible: {
      outlineWidth: '2px',
      outlineStyle: 'solid',
      outlineColor: 'amber',
      outlineOffset: '1px',
    },
    _disabled: { opacity: '0.5', cursor: 'not-allowed' },
  },
  variants: {
    checked: {
      true: { color: 'mint', borderColor: 'mint' },
      false: { color: 'muted', borderColor: 'grid' },
    },
  },
});

export function featureValueText(
  feature: RoleFeatureChoice,
  defaultValue?: FeatureValue | null,
): string {
  if (feature.type === 'toggle') return (defaultValue ?? feature.value) === true ? 'On' : 'Off';
  const options = feature.options ?? [];
  const current = defaultValue ?? feature.value;
  return (
    options.find((option) => matchesChoice(option, String(current)))?.label ??
    String(current ?? 'host default')
  );
}

function featureOptionChoices(feature: RoleFeatureChoice): Array<{ id: string; label: string }> {
  if (feature.type === 'toggle') {
    return [
      { id: 'true', label: 'On' },
      { id: 'false', label: 'Off' },
    ];
  }
  return feature.options ?? [];
}

function chosenFeatureText(
  feature: RoleFeatureChoice,
  choices: Array<{ id: string; label: string }>,
  overrideValue?: FeatureValue,
): string | undefined {
  if (overrideValue === undefined) return undefined;
  if (feature.type === 'toggle') {
    return overrideValue === true || overrideValue === 'true' ? 'On' : 'Off';
  }
  return (
    choices.find((option) => matchesChoice(option, String(overrideValue)))?.label ??
    String(overrideValue)
  );
}

function chooseFeatureValue(feature: RoleFeatureChoice, value: string): FeatureValue | undefined {
  if (value === '') return undefined;
  return feature.type === 'toggle' ? value === 'true' : value;
}

function PermissionFeatureNote({
  feature,
  defaultValue,
}: {
  feature: RoleFeatureChoice;
  defaultValue?: FeatureValue | null;
}) {
  const valueText = featureValueText(feature, defaultValue);
  return (
    <span
      className={launcherChip}
      title={`${feature.label} ${valueText}: set in the user's settings`}
    >
      {feature.label} {valueText}
    </span>
  );
}

function LauncherFeatureSelect({
  feature,
  defaultValue,
  value,
  source,
  disabled,
  onChange,
}: {
  feature: RoleFeatureChoice;
  defaultValue?: FeatureValue | null;
  value?: FeatureValue;
  source?: string;
  disabled: boolean;
  onChange: (value: FeatureValue | undefined) => void;
}) {
  const choices = featureOptionChoices(feature);
  const displayed = chosenFeatureText(feature, choices, value) ?? `${feature.label} · default`;
  return (
    <label className={launcherFeatureField}>
      <select
        className={launcherSelect}
        aria-label={feature.label + ' override'}
        title={`${displayed} — ${feature.id}: ${String(defaultValue ?? 'unset')} · ${source ?? 'host default'}`}
        disabled={disabled}
        value={String(value ?? '')}
        onChange={(event) => onChange(chooseFeatureValue(feature, event.target.value))}
      >
        <option value="">{feature.label} · default</option>
        {choices.map((option) => (
          <option key={option.id} value={option.id}>
            {option.label}
          </option>
        ))}
      </select>
    </label>
  );
}

function SettingsToggleFeature({
  feature,
  value,
  defaultValue,
  disabled,
  onChange,
}: {
  feature: RoleFeatureChoice;
  value?: FeatureValue;
  defaultValue?: FeatureValue | null;
  disabled: boolean;
  onChange: (value: FeatureValue | undefined) => void;
}) {
  const effective = value !== undefined ? value === true || value === 'true' : defaultValue === true;
  const label = value === undefined ? (effective ? 'Default (On)' : 'Default (Off)') : effective ? 'On' : 'Off';
  return (
    <div className={settingsFeatureControlWrap}>
      <button
        type="button"
        role="switch"
        aria-checked={effective}
        aria-label={feature.label}
        className={switchButton({ checked: effective })}
        disabled={disabled}
        onClick={() => onChange(!effective)}
      >
        {label}
      </button>
      {value !== undefined ? (
        <button
          type="button"
          className={launcherButton({ selected: false })}
          aria-label={`Clear ${feature.label}`}
          disabled={disabled}
          onClick={() => onChange(undefined)}
        >
          Clear
        </button>
      ) : null}
    </div>
  );
}

function SettingsSelectFeature({
  feature,
  value,
  defaultValue,
  disabled,
  onChange,
}: {
  feature: RoleFeatureChoice;
  value?: FeatureValue;
  defaultValue?: FeatureValue | null;
  disabled: boolean;
  onChange: (value: FeatureValue | undefined) => void;
}) {
  const choices = featureOptionChoices(feature);
  const current = value === undefined ? '' : String(value);
  const matched = choices.find((option) => matchesChoice(option, current));
  const selectValue = matched ? matched.id : current;
  const stale = Boolean(current) && !matched;
  const defaultHint = defaultValue !== undefined && defaultValue !== null ? ` (${String(defaultValue)})` : '';
  return (
    <div className={settingsSelectWrap}>
      <select
        className={launcherSelect}
        aria-label={feature.label}
        disabled={disabled}
        value={selectValue}
        onChange={(event) => onChange(chooseFeatureValue(feature, event.target.value))}
      >
        <option value="">Host default{defaultHint}</option>
        {choices.map((option) => (
          <option key={option.id} value={option.id}>
            {option.label}
          </option>
        ))}
        {stale ? <option value={current}>{current} · no longer listed</option> : null}
      </select>
    </div>
  );
}

export interface CatalogFeatureControlProps {
  feature: RoleFeatureChoice;
  defaultValue?: FeatureValue | null;
  value?: FeatureValue;
  source?: string;
  disabled: boolean;
  allowPermissionBearing?: boolean;
  variant?: 'launcher' | 'settings';
  onChange: (value: FeatureValue | undefined) => void;
}

/**
 * Shared feature control for RoleLauncher (`allowPermissionBearing={false}`) and
 * Settings (`allowPermissionBearing={true}`).
 */
export function CatalogFeatureControl({
  feature,
  defaultValue,
  value,
  source,
  disabled,
  allowPermissionBearing = false,
  variant = 'launcher',
  onChange,
}: CatalogFeatureControlProps) {
  if (feature.permissionBearing && !allowPermissionBearing) {
    return <PermissionFeatureNote feature={feature} defaultValue={defaultValue} />;
  }
  if (variant === 'launcher') {
    return (
      <LauncherFeatureSelect
        feature={feature}
        defaultValue={defaultValue}
        value={value}
        source={source}
        disabled={disabled}
        onChange={onChange}
      />
    );
  }
  return (
    <div className={settingsFeatureRow} data-testid={`settings-feature-${feature.id}`}>
      <span className={settingsFeatureLabel}>
        <span>{feature.label}</span>
        {feature.permissionBearing ? (
          <span className={permissionBadge} data-testid={`feature-permission-badge-${feature.id}`}>
            permission
          </span>
        ) : null}
      </span>
      {feature.type === 'toggle' ? (
        <SettingsToggleFeature
          feature={feature}
          value={value}
          defaultValue={defaultValue}
          disabled={disabled}
          onChange={onChange}
        />
      ) : (
        <SettingsSelectFeature
          feature={feature}
          value={value}
          defaultValue={defaultValue}
          disabled={disabled}
          onChange={onChange}
        />
      )}
    </div>
  );
}
