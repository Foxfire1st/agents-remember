import { css, cva } from '../../styled-system/css';
import { matchesChoice, type RoleFeatureChoice } from '../data/paseoCatalog';
import { launcherChip, launcherSelect } from './viewTabLook';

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
  gap: '0.6rem',
  paddingBlock: '0.5rem',
  paddingInline: '0.65rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '3px',
  background: 'bg',
});

const settingsFeatureMeta = css({
  display: 'flex',
  flexDirection: 'column',
  gap: '0.15rem',
  minWidth: '0',
  flex: '1 1 12rem',
});

const settingsFeatureLabel = css({
  display: 'inline-flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  gap: '0.4rem',
  fontSize: '0.78rem',
  fontWeight: '600',
  color: 'ink',
  minWidth: '0',
});

const settingsFeatureDesc = css({
  fontSize: '0.72rem',
  color: 'muted',
  lineHeight: '1.35',
});

const settingsFeatureControlWrap = css({
  display: 'flex',
  flexDirection: 'column',
  alignItems: 'flex-end',
  gap: '0.2rem',
  flexShrink: 0,
  '@media (max-width: 40rem)': {
    alignItems: 'flex-start',
  },
});

const settingsSelectWrap = css({
  minWidth: '10rem',
  maxWidth: '16rem',
});

const permissionBadge = css({
  fontSize: '0.62rem',
  fontWeight: '700',
  letterSpacing: '0.08em',
  textTransform: 'uppercase',
  paddingInline: '0.35rem',
  paddingBlock: '0.08rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'oklch(0.82 0.16 75 / 0.55)',
  borderRadius: '2px',
  color: 'amber',
  background: 'oklch(0.82 0.16 75 / 0.12)',
});

const triStateGroup = css({
  display: 'inline-flex',
  alignItems: 'stretch',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bgPanel',
  overflow: 'hidden',
});

const triStateButton = cva({
  base: {
    font: 'inherit',
    fontSize: '0.72rem',
    letterSpacing: '0.04em',
    paddingInline: '0.58rem',
    paddingBlock: '0.24rem',
    border: 'none',
    borderRightWidth: '1px',
    borderRightStyle: 'solid',
    borderRightColor: 'grid',
    cursor: 'pointer',
    background: 'transparent',
    color: 'muted',
    transition: 'background-color 120ms ease, color 120ms ease',
    '&:last-child': { borderRightWidth: '0' },
    _hover: { color: 'ink' },
    _focusVisible: {
      outlineWidth: '2px',
      outlineStyle: 'solid',
      outlineColor: 'amber',
      outlineOffset: '-2px',
    },
    _disabled: { opacity: '0.5', cursor: 'not-allowed' },
  },
  variants: {
    tone: {
      idle: { background: 'transparent', color: 'muted' },
      neutral: { background: 'oklch(0.26 0.02 250)', color: 'ink', fontWeight: '600' },
      caution: { background: 'amber', color: 'bg', fontWeight: '700', _hover: { color: 'bg' } },
      active: { background: 'oklch(0.85 0.13 200 / 0.2)', color: 'cyan', fontWeight: '700' },
    },
  },
});

const clearOverrideLink = css({
  font: 'inherit',
  fontSize: '0.68rem',
  color: 'muted',
  background: 'transparent',
  border: 'none',
  padding: '0',
  cursor: 'pointer',
  textDecoration: 'underline',
  textUnderlineOffset: '2px',
  _hover: { color: 'ink' },
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '2px',
  },
  _disabled: { opacity: '0.5', cursor: 'not-allowed' },
});

const FEATURE_DESCRIPTIONS: Readonly<Record<string, string>> = {
  auto_accept: 'Automatically approve tool prompts',
  plan_mode: 'Require plan approval before applying changes',
};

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

type TriStateMode = 'default' | 'off' | 'on';

function resolveTriState(
  value: FeatureValue | undefined,
  permissionBearing: boolean,
): { mode: TriStateMode; onTone: 'idle' | 'caution' | 'active' } {
  const mode: TriStateMode =
    value === undefined ? 'default' : value === true || value === 'true' ? 'on' : 'off';
  const onTone = mode !== 'on' ? 'idle' : permissionBearing ? 'caution' : 'active';
  return { mode, onTone };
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
  const { mode, onTone } = resolveTriState(value, feature.permissionBearing);
  const defaultLabel = defaultValue === true ? 'On' : 'Off';
  return (
    <div className={settingsFeatureControlWrap}>
      <div
        role="radiogroup"
        aria-label={feature.label}
        className={triStateGroup}
        data-testid={`settings-feature-tristate-${feature.id}`}
      >
        <button
          type="button"
          role="radio"
          aria-checked={mode === 'default'}
          title={`Default (${defaultLabel})`}
          className={triStateButton({ tone: mode === 'default' ? 'neutral' : 'idle' })}
          disabled={disabled}
          onClick={() => onChange(undefined)}
        >
          Default
        </button>
        <button
          type="button"
          role="radio"
          aria-checked={mode === 'off'}
          className={triStateButton({ tone: mode === 'off' ? 'neutral' : 'idle' })}
          disabled={disabled}
          onClick={() => onChange(false)}
        >
          Off
        </button>
        <button
          type="button"
          role="radio"
          aria-checked={mode === 'on'}
          data-caution={onTone === 'caution' ? 'true' : undefined}
          className={triStateButton({ tone: onTone })}
          disabled={disabled}
          onClick={() => onChange(true)}
        >
          On
        </button>
      </div>
      {value !== undefined ? (
        <button
          type="button"
          className={clearOverrideLink}
          aria-label={`Clear ${feature.label}`}
          disabled={disabled}
          onClick={() => onChange(undefined)}
        >
          Clear override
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
  const description = FEATURE_DESCRIPTIONS[feature.id];
  return (
    <div className={settingsFeatureRow} data-testid={`settings-feature-${feature.id}`}>
      <div className={settingsFeatureMeta}>
        <span className={settingsFeatureLabel}>
          <span>{feature.label}</span>
          {feature.permissionBearing ? (
            <span className={permissionBadge} data-testid={`feature-permission-badge-${feature.id}`}>
              permission
            </span>
          ) : null}
        </span>
        {description ? <span className={settingsFeatureDesc}>{description}</span> : null}
      </div>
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
