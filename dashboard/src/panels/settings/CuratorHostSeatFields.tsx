import type { RoleAgentChoice } from '../../data/paseoCatalog';
import type { CuratorProfileSettings } from '../../data/settingsApi';
import { launcherSelect } from '../../grammar/viewTabLook';
import {
  computePromptBudgetReadout,
  DEFAULT_HARNESS_OVERHEAD_TOKENS,
  DEFAULT_MAX_ITEMS_HOST_SEAT,
  PINNED_PASEO_VERSION,
  SUPPORTED_HOST_SEAT_HARNESS,
} from './curatorPipelineModel';
import { harnessesForRole } from './model';
import { flatSwitchRow, hairlineGroup } from './secondaryStyles';
import {
  fieldBox,
  fieldLabel,
  formGrid,
  hintText,
  switchButton,
  textInput,
  warningText,
} from './styles';

export function updateProfileField<K extends keyof CuratorProfileSettings>(
  profile: CuratorProfileSettings,
  key: K,
  value: CuratorProfileSettings[K] | undefined,
): CuratorProfileSettings {
  const next = { ...profile };
  if (value === undefined || value === '') delete next[key];
  else next[key] = value;
  return next;
}

function parseOptionalPosInt(text: string): number | undefined {
  const trimmed = text.trim();
  if (!trimmed) return undefined;
  if (!/^\d+$/.test(trimmed)) return Number.NaN;
  const parsed = Number.parseInt(trimmed, 10);
  return Number.isSafeInteger(parsed) && parsed >= 1 ? parsed : Number.NaN;
}

function parseOptionalPosNumber(text: string): number | undefined {
  const trimmed = text.trim();
  if (!trimmed) return undefined;
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : Number.NaN;
}

export function PositiveIntInput({
  label,
  ariaLabel,
  value,
  placeholder,
  disabled,
  onChange,
}: {
  label: string;
  ariaLabel: string;
  value: number | undefined;
  placeholder: string;
  disabled: boolean;
  onChange: (next: number | undefined) => void;
}) {
  return (
    <label className={fieldBox}>
      <span className={fieldLabel}>{label}</span>
      <input
        type="number"
        min={1}
        step={1}
        className={textInput}
        aria-label={ariaLabel}
        placeholder={placeholder}
        disabled={disabled}
        value={value === undefined ? '' : String(value)}
        onChange={(event) => {
          const parsed = parseOptionalPosInt(event.target.value);
          if (parsed === undefined || !Number.isNaN(parsed)) onChange(parsed);
        }}
      />
    </label>
  );
}

export function TimeoutInput({
  value,
  defaultSeconds,
  disabled,
  onChange,
}: {
  value: number | undefined;
  defaultSeconds: number;
  disabled: boolean;
  onChange: (next: number | undefined) => void;
}) {
  return (
    <label className={fieldBox}>
      <span className={fieldLabel}>Timeout (s)</span>
      <input
        type="number"
        min={1}
        step="any"
        className={textInput}
        aria-label="Profile timeoutSeconds"
        placeholder={`${defaultSeconds} (default)`}
        disabled={disabled}
        value={value === undefined ? '' : String(value)}
        onChange={(event) => {
          const parsed = parseOptionalPosNumber(event.target.value);
          if (parsed === undefined || !Number.isNaN(parsed)) onChange(parsed);
        }}
      />
    </label>
  );
}

function HostSeatHarnessField({
  profile,
  agents,
  customHarnesses,
  disabled,
  onChange,
}: {
  profile: CuratorProfileSettings;
  agents: RoleAgentChoice[];
  customHarnesses: Record<string, Record<string, never>>;
  disabled: boolean;
  onChange: (next: CuratorProfileSettings) => void;
}) {
  const choices = harnessesForRole(agents, customHarnesses, { allowCuratorPipeline: false });
  const ids = new Set(choices.map((item) => item.id));
  if (!ids.has(SUPPORTED_HOST_SEAT_HARNESS)) {
    choices.unshift({
      id: SUPPORTED_HOST_SEAT_HARNESS,
      label: 'Claude',
      models: [],
      modelsKnown: false,
      modesKnown: false,
    });
  }
  const current = profile.harness ?? '';
  const unlisted = Boolean(current) && !choices.some((item) => item.id === current);
  const unsupported = Boolean(current) && current !== SUPPORTED_HOST_SEAT_HARNESS;

  return (
    <label className={fieldBox}>
      <span className={fieldLabel}>Harness</span>
      <select
        className={launcherSelect}
        aria-label="Profile harness"
        disabled={disabled}
        value={current}
        onChange={(event) => onChange(updateProfileField(profile, 'harness', event.target.value))}
      >
        <option value="">Select harness…</option>
        {choices.map((item) => (
          <option key={item.id} value={item.id}>
            {item.label}
          </option>
        ))}
        {unlisted ? <option value={current}>{current} (custom)</option> : null}
      </select>
      <span className={hintText}>
        <code>{SUPPORTED_HOST_SEAT_HARNESS}</code> is the supported <code>host_seat</code> harness
        on pinned Paseo {PINNED_PASEO_VERSION}.
      </span>
      {unsupported ? (
        <span role="alert" className={warningText} data-testid="curator-host-seat-harness-warning">
          Harness &ldquo;{current}&rdquo; is not supported for <code>host_seat</code> on pinned
          Paseo {PINNED_PASEO_VERSION}; only <code>{SUPPORTED_HOST_SEAT_HARNESS}</code> passes
          server-exclusion checks.
        </span>
      ) : null}
    </label>
  );
}

function HostSeatBudgetFields({
  profile,
  effMax,
  defaultTimeoutSeconds,
  disabled,
  onChange,
}: {
  profile: CuratorProfileSettings;
  effMax: number;
  defaultTimeoutSeconds: number;
  disabled: boolean;
  onChange: (next: CuratorProfileSettings) => void;
}) {
  return (
    <>
      <PositiveIntInput
        label="Max context"
        ariaLabel="Profile maxContext"
        value={profile.maxContext}
        placeholder="200000"
        disabled={disabled}
        onChange={(val) => onChange(updateProfileField(profile, 'maxContext', val))}
      />
      <PositiveIntInput
        label="Max tokens"
        ariaLabel="Profile maxTokens"
        value={profile.maxTokens}
        placeholder={`${effMax} (auto)`}
        disabled={disabled}
        onChange={(val) => onChange(updateProfileField(profile, 'maxTokens', val))}
      />
      <PositiveIntInput
        label="Max items per batch"
        ariaLabel="Profile maxItemsPerBatch"
        value={profile.maxItemsPerBatch}
        placeholder={`${DEFAULT_MAX_ITEMS_HOST_SEAT} (default)`}
        disabled={disabled}
        onChange={(val) => onChange(updateProfileField(profile, 'maxItemsPerBatch', val))}
      />
      <PositiveIntInput
        label="Harness overhead"
        ariaLabel="Profile harnessOverheadTokens"
        value={profile.harnessOverheadTokens}
        placeholder={`${DEFAULT_HARNESS_OVERHEAD_TOKENS} (default)`}
        disabled={disabled}
        onChange={(val) => onChange(updateProfileField(profile, 'harnessOverheadTokens', val))}
      />
      <PositiveIntInput
        label="Max message chars"
        ariaLabel="Profile maxMessageChars"
        value={profile.maxMessageChars}
        placeholder="default"
        disabled={disabled}
        onChange={(val) => onChange(updateProfileField(profile, 'maxMessageChars', val))}
      />
      <TimeoutInput
        value={profile.timeoutSeconds}
        defaultSeconds={defaultTimeoutSeconds}
        disabled={disabled}
        onChange={(val) => onChange(updateProfileField(profile, 'timeoutSeconds', val))}
      />
    </>
  );
}

function ReuseSessionRow({
  reuseSession,
  disabled,
  onToggle,
}: {
  reuseSession: boolean;
  disabled: boolean;
  onToggle: () => void;
}) {
  return (
    <div className={hairlineGroup}>
      <div className={flatSwitchRow}>
        <div className={fieldBox} style={{ gap: '0.15rem' }}>
          <span className={fieldLabel}>Reuse session</span>
          <span className={hintText}>Reuse the host seat session across batches in a run.</span>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={reuseSession}
          aria-label="Reuse host_seat session"
          className={switchButton({ checked: reuseSession })}
          disabled={disabled}
          onClick={onToggle}
        >
          {reuseSession ? 'On' : 'Off'}
        </button>
      </div>
    </div>
  );
}

export function HostSeatFields({
  profile,
  agents,
  customHarnesses,
  defaultTimeoutSeconds,
  disabled,
  onChange,
}: {
  profile: CuratorProfileSettings;
  agents: RoleAgentChoice[];
  customHarnesses: Record<string, Record<string, never>>;
  defaultTimeoutSeconds: number;
  disabled: boolean;
  onChange: (next: CuratorProfileSettings) => void;
}) {
  const reuseSession = profile.reuseSession !== false;
  const effMax = computePromptBudgetReadout(profile).effectiveMaxTokens;

  return (
    <>
      <div className={formGrid}>
        <HostSeatHarnessField
          profile={profile}
          agents={agents}
          customHarnesses={customHarnesses}
          disabled={disabled}
          onChange={onChange}
        />
        <label className={fieldBox}>
          <span className={fieldLabel}>Model</span>
          <input
            type="text"
            className={textInput}
            aria-label="Profile model"
            placeholder="harness default"
            disabled={disabled}
            value={profile.model ?? ''}
            onChange={(event) => onChange(updateProfileField(profile, 'model', event.target.value))}
          />
        </label>
        <label className={fieldBox}>
          <span className={fieldLabel}>Effort</span>
          <input
            type="text"
            className={textInput}
            aria-label="Profile effort"
            placeholder="model default"
            disabled={disabled}
            value={profile.effort ?? ''}
            onChange={(event) => onChange(updateProfileField(profile, 'effort', event.target.value))}
          />
        </label>
        <HostSeatBudgetFields
          profile={profile}
          effMax={effMax}
          defaultTimeoutSeconds={defaultTimeoutSeconds}
          disabled={disabled}
          onChange={onChange}
        />
      </div>
      <ReuseSessionRow
        reuseSession={reuseSession}
        disabled={disabled}
        onToggle={() => onChange(updateProfileField(profile, 'reuseSession', !reuseSession))}
      />
    </>
  );
}
